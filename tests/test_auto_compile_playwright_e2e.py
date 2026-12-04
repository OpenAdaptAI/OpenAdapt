"""``auto_compile`` on a real headless Chromium against a real HTML form.

A stdlib ``http.server`` serves a member form. Saving is a real ``POST``
followed by a redirect to a confirmation page that shows the saved values.
``/record/<member_id>`` shows a saved record again, and the test opens it in
a separate browser context, the way a person would reopen the record.
``/drift?mode=drop_field`` makes the form leave out the email field and
``/drift?mode=rename_button`` gives the save button another id.

Skips only when Playwright or its Chromium build is not installed.
"""

from __future__ import annotations

import html
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from openadapt.auto_compile import AutoRunOutcome, PlaywrightDriver, auto_compile
from openadapt.wrap_sdk import verify_wrap_receipt

sync_api = pytest.importorskip("playwright.sync_api")

SETTLE = {"initial_delay_s": 0.3, "max_polls": 4, "budget_s": 10.0}


class MemberSite:
    """Server state: saved records and the current drift mode."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.records: list[dict[str, str]] = []
        self.posts = 0
        self.drift = ""

    def find(self, member_id: str) -> dict[str, str] | None:
        with self.lock:
            for rec in self.records:
                if rec["member_id"] == member_id:
                    return rec
        return None


def _form(drift: str) -> str:
    email = (
        ""
        if drift == "drop_field"
        else '<label>Email (required) <input id="email" name="email"></label>'
    )
    button = "submit-member" if drift == "rename_button" else "save"
    return f"""<!doctype html><title>New member</title>
<h1>New member</h1>
<form method="post" action="/save">
<label>Name (required) <input id="name" name="name"></label>
{email}
<label>Member ID (required) <input id="member_id" name="member_id"></label>
<button id="{button}" type="submit">Save member</button>
</form>"""


def _record_page(title: str, rec: dict[str, str]) -> str:
    rows = "".join(
        f"<dt>{html.escape(k)}</dt><dd>{html.escape(v)}</dd>" for k, v in rec.items()
    )
    return f"<!doctype html><title>{title}</title><h1>{title}</h1><dl>{rows}</dl>"


def _handler(site: MemberSite) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            pass

        def _page(self, status: int, body: str) -> None:
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if url.path == "/form":
                self._page(200, _form(site.drift))
            elif url.path == "/drift":
                site.drift = parse_qs(url.query).get("mode", [""])[0]
                self._page(200, f"drift: {site.drift or 'off'}")
            elif url.path.startswith(("/saved/", "/record/")):
                member_id = unquote(url.path.split("/", 2)[2])
                rec = site.find(member_id)
                if rec is None:
                    self._page(404, "<h1>No member with that ID</h1>")
                elif url.path.startswith("/saved/"):
                    self._page(200, _record_page("Member saved", rec))
                else:
                    self._page(200, _record_page("Member record", rec))
            else:
                self._page(404, "<h1>Not found</h1>")

        def do_POST(self) -> None:
            if urlsplit(self.path).path != "/save":
                self._page(404, "<h1>Not found</h1>")
                return
            size = int(self.headers.get("Content-Length") or 0)
            form = parse_qs(self.rfile.read(size).decode(), keep_blank_values=True)
            rec = {k: v[0] for k, v in form.items()}
            with site.lock:
                site.posts += 1
                site.records.append(rec)
            self.send_response(303)
            self.send_header("Location", f"/saved/{quote(rec.get('member_id', ''))}")
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


@pytest.fixture
def site() -> Iterator[tuple[str, MemberSite]]:
    state = MemberSite()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    pw = sync_api.sync_playwright().start()
    try:
        try:
            chromium = pw.chromium.launch(headless=True)
        except Exception as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Playwright's Chromium is not installed")
            raise
        yield chromium
        chromium.close()
    finally:
        pw.stop()


class MemberDriver(PlaywrightDriver):
    """A tab on the form; ``reopen_text`` opens the record in a new session."""

    def __init__(self, page: Any, base: str, browser: Any) -> None:
        super().__init__(page, timeout_ms=1500)
        self.base = base
        self.browser = browser

    def reopen_text(self, params: dict[str, Any]) -> str:
        context = self.browser.new_context()
        try:
            page = context.new_page()
            page.goto(f"{self.base}/record/{quote(str(params['member_id']))}")
            return str(page.inner_text("body"))
        finally:
            context.close()


def _params(n: int) -> dict[str, str]:
    return {
        "name": f"Ada Lovelace {n}",
        "email": f"ada{n}@example.org",
        "member_id": f"M-{n:04d}",
    }


@pytest.fixture
def run(browser, site, tmp_path, monkeypatch):
    """``run(params)`` drives one fresh tab through the same compiler."""
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    base, _state = site
    agent_calls: list[dict[str, Any]] = []

    def agent(driver: Any, params: dict[str, Any]) -> None:
        # Stands in for a model-driven agent: one call that does the task.
        agent_calls.append(dict(params))
        driver.goto(f"{base}/form")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#member_id", params["member_id"])
        driver.submit("#save")

    key = Ed25519PrivateKey.generate()
    compiler = auto_compile(
        agent,
        workflow_id="new-member",
        app="member-site",
        cache_dir=tmp_path,
        signing_key=key,
        settle_options=SETTLE,
        lease_wait_s=1.0,
        lease_poll_s=0.05,
    )

    def _run(params: dict[str, str]) -> Any:
        context = browser.new_context()
        try:
            driver = MemberDriver(context.new_page(), base, browser)
            return compiler.run(driver, params)
        finally:
            context.close()

    _run.compiler = compiler
    _run.key = key
    _run.agent_calls = agent_calls
    return _run


def test_run1_compiles_run2_replays_duplicate_skips_drift_stops(run, site):
    _base, state = site

    first = run(_params(1))
    assert first.outcome is AutoRunOutcome.VERIFIED, first.reason
    assert first.mode == "cold" and first.agent_calls == 1 and first.submits == 1
    assert first.compiled and first.program_path is not None
    assert first.receipt.checked_how == "reopened"
    program = run.compiler.load_program()
    assert [(s.op, s.target, s.param) for s in program.steps][1:] == [
        ("fill", "#name", "name"),
        ("fill", "#email", "email"),
        ("fill", "#member_id", "member_id"),
    ]
    assert program.commit_target == "#save"
    assert "required" not in program.error_markers  # on the form before saving

    second = run(_params(2))
    assert second.outcome is AutoRunOutcome.VERIFIED, second.reason
    assert second.mode == "warm" and second.agent_calls == 0
    assert len(run.agent_calls) == 1
    assert second.receipt.checked_how == "reopened"
    assert verify_wrap_receipt(second.receipt, trusted_keys=[run.key.public_key()])
    assert not verify_wrap_receipt(
        second.receipt, trusted_keys=[Ed25519PrivateKey.generate().public_key()]
    )
    assert state.find("M-0002") == {
        "name": "Ada Lovelace 2",
        "email": "ada2@example.org",
        "member_id": "M-0002",
    }

    again = run(_params(2))
    assert again.outcome is AutoRunOutcome.DUPLICATE_SKIPPED
    assert again.submits == 0 and state.posts == 2 and len(state.records) == 2

    state.drift = "drop_field"
    drifted = run(_params(3))
    assert drifted.outcome is AutoRunOutcome.STOPPED
    assert "#email" in drifted.reason and drifted.submits == 0
    assert drifted.agent_calls == 0
    assert drifted.receipt.outcome == "blocked"
    assert state.posts == 2 and state.find("M-0003") is None


def test_renamed_save_button_stops_and_holds_the_record(run, site):
    _base, state = site
    assert run(_params(1)).verified

    state.drift = "rename_button"
    drifted = run(_params(4))
    assert drifted.outcome is AutoRunOutcome.STOPPED
    assert not drifted.verified and state.posts == 1
    assert state.find("M-0004") is None
    # The click may have been sent, so the record stays held: a retry with
    # the form fixed still stops until a person checks it.
    state.drift = ""
    retry = run(_params(4))
    assert retry.outcome is AutoRunOutcome.STOPPED and state.posts == 1
