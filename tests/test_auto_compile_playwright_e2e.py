"""``auto_compile`` on a real headless Chromium against a real HTML form.

A stdlib ``http.server`` serves a member form. Saving is a real ``POST``
followed by a redirect to a confirmation page that, like many apps, repeats
what was typed. ``/record/<member_id>`` shows what the store kept, and
``PlaywrightDriver(reopen_url=...)`` opens it in a new tab, the way a person
reopens the record. Drift modes: ``drop_field`` leaves out the email field,
``rename_button`` gives the save button another id, ``rename_field`` gives
the email input another id, and ``partial`` stores the record without the
email while the confirmation page still shows it.

Skips only when Playwright or its Chromium build is not installed.
"""

from __future__ import annotations

import html
import re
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
        self.typed: dict[str, dict[str, str]] = {}
        self.posts = 0
        self.drift = ""
        self.footer = False
        self.record_error = False

    def find(self, member_id: str) -> dict[str, str] | None:
        with self.lock:
            for rec in self.records:
                if rec["member_id"] == member_id:
                    return rec
        return None


def _form(drift: str) -> str:
    email_id = "email_address" if drift == "rename_field" else "email"
    email = (
        ""
        if drift == "drop_field"
        else f'<label>Email (required) <input id="{email_id}" name="email"></label>'
    )
    button = "submit-member" if drift == "rename_button" else "save"
    return f"""<!doctype html><title>New member</title>
<h1>New member</h1>
<form method="post" action="/save">
<label>Name (required) <input id="name" name="name"></label>
{email}
<label>Member ID (required) <input id="member_id" name="member_id"></label>
<button id="{button}" type="submit"><span id="save-caption">Save member</span></button>
</form>"""


def _record_page(
    title: str, rec: dict[str, str], footer: str = "", error: bool = False
) -> str:
    rows = "".join(
        f'<dt>{html.escape(k)}</dt><dd data-field="{html.escape(k)}">'
        f"{html.escape(v)}</dd>"
        for k, v in rec.items()
    )
    help_footer = f"<footer>Questions? Write to {html.escape(footer)}</footer>"
    alert = '<p role="alert">Error: not saved</p>' if error else ""
    return (
        f"<!doctype html><title>{title}</title><h1>{title}</h1>{alert}<dl>{rows}</dl>"
        + (help_footer if footer else "")
    )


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
                    shown = site.typed.get(member_id, rec)
                    self._page(200, _record_page("Member saved", shown))
                else:
                    # The help footer repeats the address that was typed,
                    # whether or not the store kept it.
                    typed = site.typed.get(member_id, {}).get("email", "")
                    footer = typed if site.footer else ""
                    self._page(
                        200,
                        _record_page("Member record", rec, footer, site.record_error),
                    )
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
                site.typed[rec.get("member_id", "")] = dict(rec)
                if site.drift == "partial":
                    rec.pop("email", None)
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


def _params(n: int) -> dict[str, str]:
    return {
        "name": f"Ada Lovelace {n}",
        "email": f"ada{n}@example.org",
        "member_id": f"M-{n:04d}",
    }


def _make_run(browser, base, cache_dir, *, save="submit", **options):
    """``run(params)`` drives one fresh tab through one compiler. ``save`` is
    how the agent saves: ``submit``, ``click`` (clicks the button itself) or
    ``raw_page`` (reaches for the Playwright page)."""
    agent_calls: list[dict[str, Any]] = []

    def agent(driver: Any, params: dict[str, Any]) -> None:
        # Stands in for a model-driven agent: one call that does the task.
        agent_calls.append(dict(params))
        driver.goto(f"{base}/form")
        driver.fill("#name", params["name"])
        driver.fill("#email", params["email"])
        driver.fill("#member_id", params["member_id"])
        if save == "click":
            driver.click("#save")
        elif save == "caption":
            driver.click("#save-caption")
        elif save == "raw_page":
            driver.page.click("#save")
        else:
            driver.submit("#save")

    key = Ed25519PrivateKey.generate()
    compiler = auto_compile(
        agent,
        workflow_id="new-member",
        app="member-site",
        cache_dir=cache_dir,
        signing_key=key,
        settle_options=SETTLE,
        lease_wait_s=1.0,
        lease_poll_s=0.05,
        **options,
    )

    def _run(params: dict[str, str]) -> Any:
        context = browser.new_context()
        try:
            driver = PlaywrightDriver(
                context.new_page(),
                timeout_ms=1500,
                reopen_url=f"{base}/record/{{member_id}}",
                reopen_fields={
                    k: f'[data-field="{k}"]' for k in ("name", "email", "member_id")
                },
            )
            return compiler.run(driver, params)
        finally:
            context.close()

    _run.compiler = compiler
    _run.key = key
    _run.agent_calls = agent_calls
    return _run


@pytest.fixture
def make_run(browser, site, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENADAPT_LEASE_URL", raising=False)
    base, _state = site
    count = iter(range(100))
    return lambda **kw: _make_run(browser, base, tmp_path / str(next(count)), **kw)


@pytest.fixture
def run(make_run):
    return make_run()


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
    # "required" labels the form; it is kept and judged per run and surface.
    assert "required" in program.error_markers
    assert program.reopened_error_lines == {}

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


def test_partial_save_behind_a_full_banner_stops(run, site):
    """The confirmation page shows every typed value; the stored record has
    no email. Reopening it in a new tab catches that."""
    _base, state = site
    assert run(_params(1)).verified

    state.drift = "partial"
    result = run(_params(5))
    assert result.outcome is AutoRunOutcome.STOPPED and not result.verified
    assert result.submits == 1
    assert "reopened:#email" in result.reason
    assert "post_save_screen:#email" not in result.reason  # the banner held
    assert state.typed["M-0005"]["email"] == "ada5@example.org"
    assert "email" not in state.find("M-0005")
    # The record page has no email element to read: not shown, so uncertain.
    assert result.receipt.outcome == "uncertain"
    state.drift = ""
    retry = run(_params(5))
    assert retry.outcome is AutoRunOutcome.STOPPED and state.posts == 2


def test_partial_save_on_run1_compiles_nothing(run, site):
    _base, state = site
    state.drift = "partial"
    result = run(_params(1))
    assert result.outcome is AutoRunOutcome.STOPPED
    assert result.submits == 1 and not result.compiled
    assert run.compiler.load_program() is None


def test_clicking_the_real_submit_button_is_held(make_run, site):
    """No commit_targets: the page says #save submits its form, so the
    agent's own click goes through the held save."""
    _base, state = site
    cards: list[Any] = []
    run = make_run(save="click", on_before_commit=lambda c: cards.append(c) or True)

    first = run(_params(1))
    assert first.verified and first.compiled, first.reason
    assert len(cards) == 1 and cards[0].commit_target == "#save"
    program = run.compiler.load_program()
    assert all(s.op != "click" for s in program.steps)
    assert state.posts == 1

    second = run(_params(2))
    assert second.verified and second.submits == 1 and state.posts == 2

    refused = make_run(save="click", on_before_commit=lambda c: False)(_params(3))
    assert refused.outcome is AutoRunOutcome.STOPPED and state.posts == 2


def test_agent_cannot_reach_the_raw_page(make_run, site):
    _base, state = site
    result = make_run(save="raw_page")(_params(1))
    assert result.outcome is AutoRunOutcome.STOPPED
    assert "AttributeError" in result.reason and state.posts == 0


def test_renamed_field_is_repaired_from_a_masked_page(make_run, site):
    _base, state = site
    seen: list[tuple[str, str]] = []

    def repair(twin: str, failed: str) -> str | None:
        # The id is a placeholder in the masked page; the name attribute
        # "email" is a common form word and stays readable. The placeholder
        # is turned back into the real id on this computer.
        seen.append((twin, failed))
        found = re.search(r'<input id="(SYM_[0-9A-F]{8})" name="email"', twin)
        return f"#{found.group(1)}" if found else None

    run = make_run(on_drift_repair=repair, repair_labels=("email",))
    assert run(_params(1)).verified
    state.drift = "rename_field"

    healed = run(_params(6))
    assert healed.outcome is AutoRunOutcome.VERIFIED, healed.reason
    assert healed.repaired == (("#email", "#email_address"),)
    assert healed.receipt.checked_how == "reopened"
    assert state.find("M-0006")["email"] == "ada6@example.org"
    twin, failed = seen[0]
    assert failed == "#email"
    for value in _params(6).values():
        assert value not in twin
    assert "email_address" not in twin and "Ada" not in twin
    assert "#email_address" in [s.target for s in run.compiler.load_program().steps]


def test_dropped_field_shown_in_a_help_footer_is_not_verified(run, site):
    """The store drops the email; the reopened page still shows the typed
    address in its help footer. Only the field's own element counts."""
    _base, state = site
    state.drift, state.footer = "partial", True
    result = run(_params(1))
    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:#email" in result.reason
    assert result.submits == 1 and not result.compiled
    assert run.compiler.load_program() is None
    assert result.receipt.outcome in ("uncertain", "refuted")


def test_error_on_the_reopened_record_page_stops(run, site):
    """Every field of the reopened record holds its value, but the page says
    ``Error: not saved`` beside them. The page's text is read apart from the
    fields, so the error stops the run."""
    _base, state = site
    state.record_error = True
    result = run(_params(1))
    assert result.outcome is AutoRunOutcome.STOPPED, result.reason
    assert "reopened:error_text" in result.reason
    assert "reopened:#email" not in result.reason
    assert not result.compiled and run.compiler.load_program() is None


def test_caption_inside_a_submit_button_is_a_save_control(make_run, site, browser):
    """Clicking the caption ``<span>`` activates the submit button around it,
    so listing the caption in safe_clicks doesn't make it an ordinary click."""
    base, state = site
    page = browser.new_page()
    try:
        page.set_content(
            '<form><button type="submit"><span id="cap">Save</span></button>'
            '<label id="go-label" for="go">Go</label><input id="go" type="submit">'
            '<button type="button"><span id="plain">Close</span></button></form>'
        )
        driver = PlaywrightDriver(page)
        assert driver.is_submit_control("#cap") is True
        assert driver.is_submit_control("#go-label") is True
        assert driver.is_submit_control("#plain") is False
    finally:
        page.close()

    run = make_run(save="caption", safe_clicks=("#save-caption",))
    result = run(_params(1))
    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "submits its form" in result.reason and state.posts == 0


def test_two_selectors_for_one_element_never_verify_two_fields(browser, site):
    """``[data-field="email"]`` and ``dd[data-field="email"]`` are one element
    of the reopened record: neither field is read from it."""
    base, state = site
    state.records.append(_params(1))
    context = browser.new_context()
    try:
        driver = PlaywrightDriver(
            context.new_page(),
            reopen_url=f"{base}/record/{{member_id}}",
            reopen_fields={
                "email": '[data-field="email"]',
                "backup_email": 'dd[data-field="email"]',
                "member_id": '[data-field="member_id"]',
            },
        )
        read = driver.read_reopened(
            _params(1),
            {"#email": "email", "#backup": "backup_email", "#member_id": "member_id"},
        )
    finally:
        context.close()
    assert read.fields == {"#member_id": "M-0001"}


def test_button_with_an_unknown_type_is_a_submit_control(browser, tmp_path):
    """The browser treats ``type="save-now"`` as a submit button. It is held,
    never clicked as a listed safe click, on Run 1 and on replay."""
    from openadapt.auto_compile import (
        CommitRejected,
        CompiledProgram,
        ProgramStep,
        _Recorder,
    )

    context = browser.new_context()
    page = context.new_page()
    try:
        page.set_content(
            '<form onsubmit="window.sent = (window.sent || 0) + 1; return false">'
            '<button id="go" type="save-now">Go</button>'
            '<button class="twin" type="button">A</button>'
            '<button class="twin" type="button">B</button></form>'
        )
        driver = PlaywrightDriver(page, timeout_ms=1500)
        assert driver.is_submit_control("#go") is True
        with pytest.raises(LookupError, match="matches 2 elements"):
            driver.is_submit_control(".twin")

        recorder = _Recorder(driver, lambda _t: None, safe_clicks=("#go",))
        with pytest.raises(CommitRejected, match="submits its form"):
            recorder.click("#go")

        compiler = auto_compile(
            lambda d, p: None,
            workflow_id="w",
            cache_dir=tmp_path,
            signing_key=False,
            safe_clicks=("#go",),
        )
        program = CompiledProgram(
            workflow_id="w",
            app="app",
            steps=(ProgramStep("click", "#go"),),
            commit_target="#save",
            params=(),
            item_key_fields=(),
            error_markers=(),
            check_reopened=True,
            source_trace_sha256="",
        )
        done = compiler._replay_step(driver, program.steps[0], {}, program)
        assert "submits its form" in done.reason
        with pytest.raises(RuntimeError, match="submits its form"):
            driver.click_unless_submit("#go")
        assert page.evaluate("window.sent || 0") == 0
    finally:
        context.close()


def test_page_that_cant_open_a_second_tab_stops_before_typing(browser, site, tmp_path):
    """A page from ``browser.new_page()`` can't open the verification tab.
    The run stops before the form is touched, not after the save."""
    base, state = site
    typed: list[str] = []

    def agent(driver: Any, params: dict[str, Any]) -> None:
        typed.append("called")
        driver.goto(f"{base}/form")
        driver.fill("#name", params["name"])
        driver.submit("#save")

    compiler = auto_compile(
        agent, workflow_id="new-member", cache_dir=tmp_path, signing_key=False
    )
    page = browser.new_page()
    try:
        driver = PlaywrightDriver(page, reopen_url=f"{base}/record/{{member_id}}")
        assert driver.can_reopen
        with pytest.raises(Exception, match="new_context"):
            driver.check_reopen()
        result = compiler.run(driver, _params(1))
    finally:
        page.close()
    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "browser.new_context()" in result.reason
    assert typed == [] and state.posts == 0


def test_click_landing_on_a_descendant_submit_button_is_refused(browser):
    """``#panel`` itself doesn't submit, but its centre is a submit button,
    so Playwright's pointer click would press it. It is not an ordinary
    click."""
    from openadapt.auto_compile import CommitRejected, _Recorder

    context = browser.new_context()
    page = context.new_page()
    try:
        page.set_content(
            '<form onsubmit="window.sent = (window.sent || 0) + 1; return false">'
            '<div id="panel" style="width:200px;height:80px">'
            '<button type="submit" style="width:100%;height:100%">Save</button>'
            '</div><div id="plain" style="width:200px;height:40px">'
            '<button type="button">Close</button></div></form>'
        )
        driver = PlaywrightDriver(page, timeout_ms=1500)
        assert driver.is_submit_control("#panel") is True
        assert driver.is_submit_control("#plain") is False
        with pytest.raises(RuntimeError, match="submits its form"):
            driver.click_unless_submit("#panel")
        recorder = _Recorder(driver, lambda _t: None, safe_clicks=("#panel",))
        with pytest.raises(CommitRejected, match="submits its form"):
            recorder.click("#panel")
        driver.click_unless_submit("#plain")
        assert page.evaluate("window.sent || 0") == 0
    finally:
        context.close()


def test_closed_shadow_root_host_is_refused_as_ordinary_click(browser):
    """A closed shadow root with a submit button classifies as submit; opaque
    closed shadow roots (including a standard ``<div>`` projecting slotted
    light-DOM text), static custom elements (even holding a hidden submit
    button), and hidden targets with no hit point classify as unknown
    (``None``) and are refused without calling ``on_submit`` or sending an
    ordinary click, while a plain visible ``<div>`` still passes."""
    from openadapt.auto_compile import CommitRejected, _Recorder

    context = browser.new_context()
    page = context.new_page()
    try:
        page.set_content(
            '<form onsubmit="window.sent = (window.sent || 0) + 1; return false">'
            '<div id="closed-div" style="width:160px;height:40px"></div>'
            '<div id="slotted-closed" style="width:160px;height:40px"><span>Click me</span></div>'
            '<my-save id="closed-ce" style="display:block;width:160px;height:40px"></my-save>'
            '<my-badge id="static-ce" style="display:block;width:160px;height:40px">Info'
            '<button type="submit" style="display:none">HiddenInCustom</button></my-badge>'
            '<button id="hidden-submit" type="submit" style="display:none">HiddenSubmit</button>'
            '<div id="hidden-wrap" style="display:none"><button type="submit">WrapSubmit</button></div>'
            '<div id="hidden-div" style="display:none">Hidden</div>'
            '<div id="plain-div" style="width:160px;height:40px">'
            '<button type="button">Close</button></div>'
            "</form>"
            "<script>"
            "const r1 = document.getElementById('closed-div').attachShadow({mode: 'closed'});"
            "const f1 = document.createElement('form');"
            'f1.innerHTML = \'<button type="submit" style="width:160px;height:40px"><span>Save</span></button>\';'
            "r1.appendChild(f1);"
            "const r2 = document.getElementById('closed-ce').attachShadow({mode: 'closed'});"
            'r2.innerHTML = \'<button type="button" style="width:160px;height:40px">Action</button>\';'
            "const r3 = document.getElementById('slotted-closed').attachShadow({mode: 'closed'});"
            'r3.innerHTML = \'<button type="button" style="width:160px;height:40px"><slot></slot></button>\';'
            "</script>"
        )
        driver = PlaywrightDriver(page, timeout_ms=1500)
        assert driver.is_submit_control("#closed-div") is True
        for target in (
            "#slotted-closed",
            "#closed-ce",
            "#static-ce",
            "#hidden-submit",
            "#hidden-wrap",
            "#hidden-div",
        ):
            assert driver.is_submit_control(target) is None, target
        assert driver.is_submit_control("#plain-div") is False

        with pytest.raises(RuntimeError, match="submits its form"):
            driver.click_unless_submit("#closed-div")
        for target in (
            "#slotted-closed",
            "#closed-ce",
            "#static-ce",
            "#hidden-submit",
            "#hidden-wrap",
            "#hidden-div",
        ):
            with pytest.raises(RuntimeError, match="could not be read"):
                driver.click_unless_submit(target)
            submitted: list[str] = []
            recorder = _Recorder(driver, submitted.append, safe_clicks=(target,))
            with pytest.raises(CommitRejected, match="could not be read"):
                recorder.click(target)
            assert submitted == [], target
            unlisted = _Recorder(driver, submitted.append)
            with pytest.raises(CommitRejected, match="could not be read"):
                unlisted.click(target)
            assert submitted == [], target

        driver.click_unless_submit("#plain-div")
        assert page.evaluate("window.sent || 0") == 0
    finally:
        context.close()


def test_clipped_container_and_visibility_hidden_overlap(browser):
    """A container clipped by the viewport is classified and clicked at the
    same integer visible padding-box point across JS, CDP, and Playwright
    (even with an 8 px border or a fractional visible center), and a
    ``visibility:hidden`` button overlapping a visible sibling submit button
    returns ``None`` and never triggers ``on_submit``."""
    from openadapt.auto_compile import CommitRejected, _Recorder

    context = browser.new_context(viewport={"width": 440, "height": 300})
    page = context.new_page()
    try:
        page.set_content(
            '<form onsubmit="window.sent = (window.sent || 0) + 1; return false">'
            '<div id="row" style="position:fixed;left:200px;top:10px;width:500px;height:50px;background:#eee">'
            '<button id="row-sub" type="submit" style="position:absolute;left:90px;top:0;width:80px;height:50px">Save</button>'
            "</div>"
            '<div id="bordered-row" style="position:fixed;left:200px;top:70px;width:500px;height:60px;border:8px solid #333;box-sizing:border-box;background:#eee">'
            '<button id="b-child" type="button" style="position:absolute;left:96px;top:0;width:40px;height:44px">Info</button>'
            "</div>"
            '<div id="frac-row" style="position:fixed;left:201px;top:140px;width:500px;height:50px;background:#eee">'
            '<button id="f-left" type="button" style="position:absolute;left:100px;top:0;width:20px;height:50px">L</button>'
            '<button id="f-right" type="button" style="position:absolute;left:120px;top:0;width:20px;height:50px">R</button>'
            "</div>"
            '<div id="zoom-row" style="position:fixed;left:180px;top:200px;width:500px;height:60px;border:8px solid #333;box-sizing:border-box;zoom:1.2;pointer-events:auto">'
            '<span id="z-left" style="position:absolute;left:0;top:0;width:88.75px;height:100%">L</span>'
            '<span id="z-right" style="position:absolute;left:88.75px;top:0;width:120px;height:100%">R</span>'
            "</div>"
            '<div style="position:fixed;left:20px;top:210px;width:120px;height:40px">'
            '<button id="vis-sub" type="submit" style="position:absolute;inset:0">RealSave</button>'
            '<button id="hidden-over" type="submit" style="position:absolute;inset:0;visibility:hidden">Ghost</button>'
            "</div>"
            "</form>"
            "<script>"
            "window.clicks = [];"
            "document.addEventListener('click', e => window.clicks.push({id: e.target.id, x: e.clientX, y: e.clientY}));"
            "</script>"
        )
        driver = PlaywrightDriver(page, timeout_ms=1500)

        # Clipped container: visible region is x in [200, 440], center x=320 hits #row-sub (x in [290, 370]).
        assert driver.is_submit_control("#row") is True
        with pytest.raises(RuntimeError, match="submits its form"):
            driver.click_unless_submit("#row")
        recorder = _Recorder(driver, lambda _t: None, safe_clicks=("#row",))
        with pytest.raises(CommitRejected, match="submits its form"):
            recorder.click("#row")

        # Bordered (8 px) clipped container: padding box starts at x=208, visible center x=324, y=100 hits #b-child.
        assert driver.is_submit_control("#bordered-row") is False
        driver.click_unless_submit("#bordered-row")
        assert page.evaluate("window.clicks[window.clicks.length - 1]") == {
            "id": "b-child",
            "x": 324,
            "y": 100,
        }

        # Fractional visible center (x=320.5): JS, CDP, and dispatch all use integer x=320, y=165 -> #f-left.
        from unittest.mock import patch

        from playwright.sync_api import CDPSession

        cdp_points: list[tuple[int, int]] = []
        orig_send = CDPSession.send

        def _trace_send(self_cdp: Any, method: str, params: Any = None) -> Any:
            if method == "DOM.getNodeForLocation" and isinstance(params, dict):
                cdp_points.append((params["x"], params["y"]))
            return orig_send(self_cdp, method, params)

        with patch.object(CDPSession, "send", _trace_send):
            assert driver.is_submit_control("#frac-row") is False
            driver.click_unless_submit("#frac-row")
        assert cdp_points == [(320, 165), (320, 165)]
        assert page.evaluate("window.clicks[window.clicks.length - 1]") == {
            "id": "f-left",
            "x": 320,
            "y": 165,
        }

        # CSS zoom (1.2) with an 8 px border yields fractional computed border (7.5px); refused as unknown.
        clicks_before_zoom = page.evaluate("window.clicks.length")
        assert driver.is_submit_control("#zoom-row") is None
        with pytest.raises(RuntimeError, match="could not be read"):
            driver.click_unless_submit("#zoom-row")
        zoom_submits: list[str] = []
        for kwargs in ({}, {"safe_clicks": ("#zoom-row",)}):
            rec = _Recorder(driver, zoom_submits.append, **kwargs)
            with pytest.raises(CommitRejected, match="could not be read"):
                rec.click("#zoom-row")
        assert zoom_submits == []
        assert page.evaluate("window.clicks.length") == clicks_before_zoom

        # visibility:hidden button overlapping a visible sibling submit button returns None and never invokes on_submit.
        assert driver.is_submit_control("#hidden-over") is None
        with pytest.raises(RuntimeError, match="could not be read"):
            driver.click_unless_submit("#hidden-over")
        submitted: list[str] = []
        for kwargs in ({}, {"safe_clicks": ("#hidden-over",)}):
            rec = _Recorder(driver, submitted.append, **kwargs)
            with pytest.raises(CommitRejected, match="could not be read"):
                rec.click("#hidden-over")
        assert submitted == []
        assert page.evaluate("window.sent || 0") == 0
    finally:
        context.close()


def test_offscreen_scroll_producing_fractional_scroll_offset_is_refused(browser):
    """Under ``--force-device-scale-factor=2``, ``scrollIntoView`` on an
    offscreen row lands on a fractional ``scrollY`` (e.g. ``630.5``). Every
    entry point starting from an unscrolled page must check the scroll offset
    *after* scrolling and refuse with zero clicks and zero submits."""
    from openadapt.auto_compile import CommitRejected, _Recorder

    html = (
        '<body style="margin:0">'
        '<form onsubmit="window.sent = (window.sent || 0) + 1; return false">'
        '<div style="width:1200px;height:1800px;position:relative">'
        '<div id="offscreen-row" style="position:absolute;left:210px;top:750px;width:500px;height:61px;border:8px solid #333;box-sizing:border-box;background:#eee">'
        '<button type="button" style="position:absolute;left:100px;top:0;width:80px;height:45px">Info</button>'
        "</div></div></form>"
        "<script>"
        "window.clicks = 0;"
        "document.addEventListener('click', () => { window.clicks += 1; });"
        "</script></body>"
    )

    hidpi = browser.browser_type.launch(
        headless=True, args=["--force-device-scale-factor=2"]
    )
    try:

        def _fresh_page():
            ctx = hidpi.new_context(viewport={"width": 440, "height": 300})
            pg = ctx.new_page()
            pg.set_content(html)
            assert pg.evaluate("[window.scrollX, window.scrollY]") == [0, 0]
            return ctx, pg

        ctx, pg = _fresh_page()
        try:
            driver = PlaywrightDriver(pg, timeout_ms=1500)
            assert driver.is_submit_control("#offscreen-row") is None
            sy = pg.evaluate("window.scrollY")
            assert not float(sy).is_integer(), sy
            assert pg.evaluate("window.clicks") == 0
        finally:
            ctx.close()

        ctx, pg = _fresh_page()
        try:
            driver = PlaywrightDriver(pg, timeout_ms=1500)
            with pytest.raises(RuntimeError, match="could not be read"):
                driver.click_unless_submit("#offscreen-row")
            assert pg.evaluate("window.clicks") == 0
            assert pg.evaluate("window.sent || 0") == 0
        finally:
            ctx.close()

        for kwargs in ({}, {"safe_clicks": ("#offscreen-row",)}):
            ctx, pg = _fresh_page()
            try:
                driver = PlaywrightDriver(pg, timeout_ms=1500)
                submitted: list[str] = []
                rec = _Recorder(driver, submitted.append, **kwargs)
                with pytest.raises(CommitRejected, match="could not be read"):
                    rec.click("#offscreen-row")
                assert submitted == []
                assert pg.evaluate("window.clicks") == 0
                assert pg.evaluate("window.sent || 0") == 0
            finally:
                ctx.close()
    finally:
        hidpi.close()


def test_reopen_url_missing_a_parameter_stops_before_typing(browser, site, tmp_path):
    """The reopen template names ``patient_id``, which the run doesn't have.
    On a page that can open a second tab, the run still stops before the
    agent types or the form is posted."""
    base, state = site
    typed: list[str] = []

    def agent(driver: Any, params: dict[str, Any]) -> None:
        typed.append("called")
        driver.goto(f"{base}/form")
        for name in ("name", "email", "member_id"):
            driver.fill(f"#{name}", params[name])
        driver.submit("#save")

    compiler = auto_compile(
        agent, workflow_id="new-member", cache_dir=tmp_path, signing_key=False
    )
    context = browser.new_context()
    try:
        driver = PlaywrightDriver(
            context.new_page(),
            timeout_ms=1500,
            reopen_url=f"{base}/record/{{patient_id}}",
            reopen_fields={"email": '[data-field="email"]'},
        )
        result = compiler.run(driver, _params(1))
    finally:
        context.close()
    assert result.outcome is AutoRunOutcome.STOPPED and result.submits == 0
    assert "patient_id" in result.reason
    assert typed == [] and state.posts == 0
