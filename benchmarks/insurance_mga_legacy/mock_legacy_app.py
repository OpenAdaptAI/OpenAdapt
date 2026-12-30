"""Local web version of the Meridian commission screens, for capture and replay demos.

Usage: python -m insurance_mga_legacy.mock_legacy_app [--port N] [--seed N]

The app listens on 127.0.0.1 only and keeps submissions in memory. Restarting it
restores the starting state. There is no login: use it with synthetic data only.
"""

from __future__ import annotations

import argparse
import sys
import threading
from collections.abc import Callable
from datetime import date
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

if not __package__:  # Allow "python mock_legacy_app.py" as well as "python -m".
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from insurance_mga_legacy.engine import (
    Hierarchy,
    Obligation,
    PolicyTransaction,
    Settlement,
    SponsorLinkError,
    TransactionType,
    format_cents,
    settle,
)
from insurance_mga_legacy.generate import DEFAULT_SEED, build_dataset

MAX_FORM_BYTES = 10_000

# A CA cancellation on day 45. It is not part of the generated dataset, so
# R_CA_CLAWBACK_90D stays unobserved until someone works this policy.
CLAWBACK_DEMO = PolicyTransaction(
    policy_id="POL-2026-09001",
    producer_id="PRD-113",
    market="CA",
    transaction_type=TransactionType.CANCELLATION,
    gross_premium_cents=500_000,
    effective_date=date(2026, 10, 20),
    transaction_date=date(2026, 12, 4),
)

STYLE = """
body{font:13px Tahoma,Verdana,sans-serif;background:#d4d0c8;margin:0;color:#000}
header{background:#0a246a;color:#fff;padding:6px 10px;font-weight:bold}
nav{background:#ece9d8;border-bottom:1px solid #808080;padding:4px 10px}
nav a{margin-right:16px;color:#000}
main{margin:10px;padding:10px;background:#ece9d8;border:2px outset #fff;max-width:920px}
h1{font-size:15px;margin:0 0 10px}h2{font-size:13px;margin:16px 0 6px}
table{border-collapse:collapse;background:#fff}
th,td{border:1px solid #808080;padding:3px 8px;text-align:left}
th{background:#d4d0c8}td.num{text-align:right;font-family:monospace}
.error{background:#fff0f0;border:2px solid #a00;padding:8px;margin:8px 0}
.ok{background:#f0fff0;border:2px solid #060;padding:8px;margin:8px 0}
"""


class AppError(Exception):
    """A request the app refuses, with the HTTP status and message to show."""

    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


class LegacyApp:
    """Policies, sponsor links and submitted payouts held by the running app."""

    def __init__(self, seed: int = DEFAULT_SEED) -> None:
        dataset = build_dataset(seed)
        self.lock = threading.Lock()
        self.hierarchy: Hierarchy = dataset.hierarchy
        self.transactions = {c.txn.policy_id: c.txn for c in dataset.cases}
        self.transactions[CLAWBACK_DEMO.policy_id] = CLAWBACK_DEMO
        self.submitted: dict[str, Settlement] = {}
        # One example per scenario, so the start screen covers every kind of case.
        samples = {c.scenario: c.txn.policy_id for c in reversed(dataset.cases)}
        self.samples = [*sorted(samples.items()), ("clawback", CLAWBACK_DEMO.policy_id)]

    def transaction(self, policy_id: str) -> PolicyTransaction:
        txn = self.transactions.get(policy_id.strip().upper())
        if txn is None:
            raise AppError(HTTPStatus.NOT_FOUND, f"Policy {policy_id!r} was not found.")
        return txn

    def settlement(self, txn: PolicyTransaction) -> Settlement:
        """The submitted result if there is one, otherwise a fresh calculation."""
        return self.submitted.get(txn.policy_id) or settle(txn, self.hierarchy)

    def submit(self, policy_id: str) -> PolicyTransaction:
        """Record the payout. Submitting the same policy again changes nothing."""
        txn = self.transaction(policy_id)
        result = self.settlement(txn)
        if result.status != "payable":
            detail = result.exception_detail or "the policy was not bound"
            raise AppError(HTTPStatus.CONFLICT, f"Payout cannot be submitted: {detail}.")
        self.submitted[txn.policy_id] = result
        return txn

    def repair_link(self, policy_id: str, sponsor_id: str) -> PolicyTransaction:
        """Replace the sponsor of a held policy's producer from its effective date."""
        txn = self.transaction(policy_id)
        if self.settlement(txn).status != "held":
            raise AppError(HTTPStatus.CONFLICT, "This policy has no sponsor link to repair.")
        sponsor = self.hierarchy.parties.get(sponsor_id.strip().upper())
        if sponsor is None or sponsor.level == "producer":
            raise AppError(HTTPStatus.BAD_REQUEST, f"{sponsor_id!r} is not an agency on file.")
        repaired = self.hierarchy.with_replaced_link(
            txn.producer_id, sponsor.producer_id, txn.effective_date
        )
        try:
            repaired.validate(txn.producer_id, txn.effective_date)
        except SponsorLinkError as exc:
            raise AppError(HTTPStatus.BAD_REQUEST, f"Link not saved: {exc}.") from exc
        self.hierarchy = repaired
        return txn


def _page(title: str, body: str) -> str:
    return (
        f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{escape(title)}'
        f" - Meridian Commission</title><style>{STYLE}</style></head><body>"
        "<header>MERIDIAN SPECIALTY MGA - Commission &amp; Producer Hierarchy v4.2</header>"
        '<nav><a href="/">Policy Lookup</a><a href="/producer">Producer Hierarchy</a>'
        "<span>SYNTHETIC DATA</span></nav>"
        f"<main><h1>{escape(title)}</h1>{body}</main></body></html>"
    )


def _link(path: str, text: str, **query: str) -> str:
    return f'<a href="{escape(f"{path}?{urlencode(query)}")}">{escape(text)}</a>'


def _table(rows: list[tuple[str, str]]) -> str:
    """A two-column table. The second column is HTML the caller has already escaped."""
    cells = "".join(f'<tr><th scope="row">{escape(k)}</th><td>{v}</td></tr>' for k, v in rows)
    return f"<table>{cells}</table>"


def render_home(app: LegacyApp) -> str:
    samples = "".join(
        f"<tr><td>{escape(name.replace('_', ' '))}</td>"
        f"<td>{_link('/policy', policy_id, policy_id=policy_id)}</td></tr>"
        for name, policy_id in app.samples
    )
    return _page(
        "Policy Lookup",
        '<form action="/policy"><label for="policy_id">Policy number</label> '
        '<input id="policy_id" name="policy_id" placeholder="POL-2026-00001" required> '
        '<button type="submit">Find</button></form><h2>Sample policies</h2>'
        f"<table><tr><th>Scenario</th><th>Policy</th></tr>{samples}</table>",
    )


def render_policy(app: LegacyApp, policy_id: str) -> str:
    txn = app.transaction(policy_id)
    producer = {"producer_id": txn.producer_id, "as_of": txn.effective_date.isoformat()}
    rows = [
        ("Policy number", escape(txn.policy_id)),
        ("State", escape(txn.market)),
        ("Transaction", escape(txn.transaction_type.value.replace("_", " "))),
        ("Line", escape(txn.line.replace("_", " "))),
        ("Effective date", txn.effective_date.isoformat()),
        ("Transaction date", txn.transaction_date.isoformat()),
        ("Batch", f"BAT-{txn.period}"),
        ("Gross premium", format_cents(txn.gross_premium_cents)),
        ("Storm surcharge", format_cents(txn.storm_surcharge_cents)),
        ("Renewal year", str(txn.renewal_year or "-")),
        ("Bound", "Yes" if txn.bound else "No"),
        ("Producer", _link("/producer", txn.producer_id, **producer)),
        ("Co-producer", escape(txn.co_producer_id or "-")),
        ("Lead share", f"{txn.lead_share_bps / 100:g}%" if txn.co_producer_id else "-"),
        ("Payout", "Submitted" if txn.policy_id in app.submitted else "Not submitted"),
    ]
    action = _link("/commission", "Calculate commission", policy_id=txn.policy_id)
    return _page(f"Policy {txn.policy_id}", f"{_table(rows)}<p>{action}</p>")


def _tree(hierarchy: Hierarchy, party_id: str, day: date, path: tuple[str, ...] = ()) -> str:
    party = hierarchy.parties.get(party_id)
    if party is None:
        return f"<li><strong>{escape(party_id)}: NOT ON FILE</strong></li>"
    label = f"{escape(party_id)} {escape(party.name)} ({escape(party.level.replace('_', ' '))})"
    if party.terminated_on is not None and party.terminated_on <= day:
        label += f" <strong>TERMINATED {party.terminated_on}</strong>"
    if party_id in path:
        return f"<li>{label} <strong>SPONSOR LOOP</strong></li>"
    parents = "".join(
        _tree(hierarchy, link.parent_id, day, (*path, party_id))
        for link in hierarchy.links_on(party_id, day)
    )
    if not parents and party.level != "mga":
        parents = "<li><strong>NO ACTIVE SPONSOR</strong></li>"
    return f"<li>{label}{f'<ul>{parents}</ul>' if parents else ''}</li>"


def render_producer(app: LegacyApp, producer_id: str, as_of: str) -> str:
    try:
        day = date.fromisoformat(as_of)
    except ValueError:
        raise AppError(HTTPStatus.BAD_REQUEST, "Enter the date as YYYY-MM-DD.") from None
    producer_id = producer_id.strip().upper()
    body = (
        '<form action="/producer"><label for="producer_id">Producer</label> '
        f'<input id="producer_id" name="producer_id" value="{escape(producer_id)}" required> '
        '<label for="as_of">As of</label> '
        f'<input id="as_of" name="as_of" value="{day}"> <button type="submit">Show</button></form>'
    )
    if producer_id:
        if producer_id not in app.hierarchy.parties:
            raise AppError(HTTPStatus.NOT_FOUND, f"Producer {producer_id!r} was not found.")
        links = "".join(
            f"<tr><td>{escape(x.parent_id)}</td><td>{x.effective_from}</td>"
            f"<td>{x.effective_to or '-'}</td><td class=num>{format_cents(x.share_bps)}%</td>"
            f"<td class=num>{format_cents(x.override_cap_cents)}</td></tr>"
            for x in app.hierarchy.links
            if x.child_id == producer_id
        )
        body += (
            f'<h2>Upline on {day}</h2><ul id="upline">{_tree(app.hierarchy, producer_id, day)}</ul>'
            "<h2>Sponsor link history</h2><table><tr><th>Sponsor</th><th>From</th>"
            f"<th>Until</th><th>Share</th><th>Override cap</th></tr>{links}</table>"
        )
    return _page("Producer Hierarchy", body)


def _payout_table(obligations: tuple[Obligation, ...]) -> str:
    rows = "".join(
        f"<tr><td>{escape(o.producer_id)}</td><td>{escape(o.rule_id)}</td>"
        f"<td class=num>{format_cents(o.amount_cents)}</td></tr>"
        for o in obligations
    )
    total = format_cents(sum(o.amount_cents for o in obligations))
    return (
        '<table id="payouts"><tr><th>Payee</th><th>Rule</th><th>Amount (USD)</th></tr>'
        f'{rows}<tr><th colspan="2">Total</th><td class=num>{total}</td></tr></table>'
    )


def render_commission(app: LegacyApp, policy_id: str) -> str:
    txn = app.transaction(policy_id)
    result = app.settlement(txn)
    hidden = f'<input type="hidden" name="policy_id" value="{escape(txn.policy_id)}">'
    if result.status == "not_bound":
        body = "<p>This policy was not bound. No commission is due.</p>"
    elif result.status == "held":
        options = "".join(
            f'<option value="{escape(p.producer_id)}">{escape(p.producer_id)} {escape(p.name)}'
            "</option>"
            for p in app.hierarchy.parties.values()
            if p.level != "producer" and p.terminated_on is None
        )
        body = (
            f'<div class="error" role="alert"><strong>{escape(result.exception_code or "")}'
            f"</strong><br>{escape(result.exception_detail or '')}<br>"
            "Payout is on hold until the sponsor link is repaired.</div>"
            f'<form method="post" action="/hierarchy/repair">{hidden}'
            f'<label for="sponsor_id">New sponsor from {txn.effective_date}</label> '
            f'<select id="sponsor_id" name="sponsor_id">{options}</select> '
            '<button type="submit">Save sponsor link</button></form>'
        )
    elif txn.policy_id in app.submitted:
        body = '<div class="ok" role="status">Payout submitted.</div>'
        body += _payout_table(result.obligations)
    else:
        body = (
            f"{_payout_table(result.obligations)}"
            f'<form method="post" action="/commission/submit">{hidden}'
            '<p><button type="submit">Submit payout</button></p></form>'
        )
    back = _link("/policy", "Back to policy", policy_id=txn.policy_id)
    return _page(f"Commission for {txn.policy_id}", f"{body}<p>{back}</p>")


class Handler(BaseHTTPRequestHandler):
    app: LegacyApp

    def do_GET(self) -> None:
        self._handle(self._get)

    def do_POST(self) -> None:
        self._handle(self._post)

    def log_message(self, format: str, *args: object) -> None:
        """Keep the console quiet."""

    def _handle(self, action: Callable[[], tuple[HTTPStatus, str]]) -> None:
        try:
            status, content = action()
        except AppError as exc:
            message = f'<div class="error" role="alert">{escape(str(exc))}</div>'
            status, content = exc.status, _page("Request not completed", message)
        payload = b"" if status is HTTPStatus.SEE_OTHER else content.encode()
        self.send_response(status)
        if status is HTTPStatus.SEE_OTHER:
            self.send_header("Location", content)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(payload)

    def _get(self) -> tuple[HTTPStatus, str]:
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        policy_id = query.get("policy_id", "")
        with self.app.lock:
            if url.path == "/":
                return HTTPStatus.OK, render_home(self.app)
            if url.path == "/policy":
                return HTTPStatus.OK, render_policy(self.app, policy_id)
            if url.path == "/commission":
                return HTTPStatus.OK, render_commission(self.app, policy_id)
            if url.path == "/producer":
                as_of = query.get("as_of", "2026-12-01")
                return HTTPStatus.OK, render_producer(self.app, query.get("producer_id", ""), as_of)
        raise AppError(HTTPStatus.NOT_FOUND, "There is no such screen.")

    def _post(self) -> tuple[HTTPStatus, str]:
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or int(length) > MAX_FORM_BYTES:
            self.close_connection = True
            raise AppError(HTTPStatus.BAD_REQUEST, "The form could not be read.")
        body = self.rfile.read(int(length)).decode("utf-8", errors="replace")
        form = {key: values[0] for key, values in parse_qs(body).items()}
        path = urlsplit(self.path).path
        with self.app.lock:
            if path == "/commission/submit":
                txn = self.app.submit(form.get("policy_id", ""))
            elif path == "/hierarchy/repair":
                txn = self.app.repair_link(form.get("policy_id", ""), form.get("sponsor_id", ""))
            else:
                raise AppError(HTTPStatus.NOT_FOUND, "There is no such action.")
        return HTTPStatus.SEE_OTHER, f"/commission?{urlencode({'policy_id': txn.policy_id})}"


def make_server(port: int = 8765, seed: int = DEFAULT_SEED) -> ThreadingHTTPServer:
    """Create a server bound to 127.0.0.1. Port 0 picks a free port."""
    handler = type("BoundHandler", (Handler,), {"app": LegacyApp(seed)})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Meridian commission screens locally.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    server = make_server(args.port, args.seed)
    print(f"Meridian commission screens: http://127.0.0.1:{server.server_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
