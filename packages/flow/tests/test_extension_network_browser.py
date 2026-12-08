"""The unpacked extension's network-save capture in real headless Chromium.

Part of OpenAdapt#1872. Loads ``chrome_extension/`` as an unpacked MV3
extension, posts to a local HTTP server with credentials in headers, cookies,
the query string and the JSON body, and reads what the service worker would
send to the native host. Only ``chrome.runtime.connectNative`` is replaced
(inside the service worker) so the outgoing messages can be read; the
``webRequest`` events and the redactor are Chrome's and the extension's own.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

EXT = Path(__file__).resolve().parents[1] / "chrome_extension"

BEARER = "live-bearer-9a8b7c6d5e4f"
COOKIE = "live-cookie-0011223344"
API_KEY = "-".join(["live", "api", "key", "99887766"])  # synthetic
QUERY_TOKEN = "live-query-token-5544"
PASSWORD = "hunter2-live-browser-password"
SECRETS = [BEARER, COOKIE, API_KEY, QUERY_TOKEN, PASSWORD]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # quiet
        pass

    def _send(self, body: bytes, ctype: str = "text/html") -> None:
        self.send_response(200 if self.command == "GET" else 201)
        self.send_header("Content-Type", ctype)
        self.send_header("Set-Cookie", f"sid={COOKIE}; Path=/")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self._send(b"<!doctype html><title>claims</title><p>form</p>")

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        if self.path.startswith("/api/stream"):
            # A streamed page: it starts loading (and its content script
            # reports in) well before the POST that loads it completes.
            self.send_response(201)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>paid</title>" + b" " * 4096)
            self.wfile.flush()
            time.sleep(0.4)
            self.wfile.write(b"<p>done</p>")
            return
        self._send(b'{"id": 7}', "application/json")


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


@pytest.fixture
def extension(tmp_path):
    sync = pytest.importorskip("playwright.sync_api")
    with sync.sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                str(tmp_path / "profile"),
                channel="chromium",
                headless=True,
                args=[
                    f"--disable-extensions-except={EXT}",
                    f"--load-extension={EXT}",
                    # A webmail host for the new-tab tests, served locally.
                    "--host-resolver-rules=MAP mail.example.test 127.0.0.1",
                ],
            )
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            try:
                workers = context.service_workers
                worker = (
                    workers[0]
                    if workers
                    else context.wait_for_event("serviceworker", timeout=15000)
                )
            except Exception as exc:  # noqa: BLE001
                pytest.skip(f"extension service worker did not start: {exc}")
            worker.evaluate(
                """() => {
              globalThis.__posted = [];
              chrome.runtime.connectNative = () => ({
                postMessage(m) { globalThis.__posted.push(JSON.parse(JSON.stringify(m))); },
                onDisconnect: { addListener() {} },
              });
            }"""
            )
            yield context, worker
        finally:
            context.close()


def _post(page, base: str) -> None:
    page.evaluate(
        """async ([base, bearer, key, token, password]) => {
          await fetch(base + '/api/claims?access_token=' + token + '&page=2', {
            method: 'POST',
            headers: {
              'Authorization': 'Bearer ' + bearer,
              'X-API-Key': key,
              'Content-Type': 'application/json',
            },
            body: JSON.stringify({claim: {id: 7, note: 'ok'}, password}),
          });
          await fetch(base + '/api/claims?page=3');
        }""",
        [base, BEARER, API_KEY, QUERY_TOKEN, PASSWORD],
    )


def _posted(worker, count: int, page) -> list[dict]:
    for _ in range(50):
        posted = worker.evaluate("() => globalThis.__posted")
        if len(posted) >= count:
            return posted
        page.wait_for_timeout(100)
    return worker.evaluate("() => globalThis.__posted")


def test_real_chrome_save_is_captured_with_secrets_withheld(extension, server):
    context, worker = extension
    page = context.new_page()
    page.goto(server + "/form")  # sets the cookie the POST will carry
    worker.evaluate("() => __openadaptExtensionBackground.setRecording(true)")
    _post(page, server)
    posted = _posted(worker, 1, page)
    saves = [
        m["evidence"] for m in posted if m["evidence"].get("kind") == "network_save"
    ]
    assert len(saves) == 1, posted  # the GET is not a save
    save = saves[0]
    assert save["method"] == "POST" and save["status"] == 201
    assert save["url"].endswith("/api/claims?access_token=<secret>&page=2")
    headers = {h["name"]: h["value"] for h in save["request_headers"]}
    assert headers["authorization"] == "<secret>"
    assert headers["x-api-key"] == "<secret>"
    assert headers["content-type"] == "application/json"
    assert save["request_body"] == {
        "claim": {"id": 7, "note": "ok"},
        "password": "<secret>",
    }
    blob = json.dumps(posted)
    for secret in SECRETS:
        assert secret not in blob, secret


def _tab_id(worker, url: str) -> int:
    return worker.evaluate(
        """async (url) => (await chrome.tabs.query({})).find((t) => t.url === url).id""",
        url,
    )


def test_real_chrome_other_tabs_are_not_captured_while_recording(extension, server):
    """A save in a tab the recording was not started on never leaves the browser."""
    context, worker = extension
    recorded = context.new_page()
    recorded.goto(server + "/form")
    other = context.new_page()  # e.g. webmail opened mid-recording
    other.goto(server + "/form?other=1")
    recorded_id = _tab_id(worker, server + "/form")
    bound = worker.evaluate(
        "(id) => __openadaptExtensionBackground.setRecording(true, id)", recorded_id
    )
    assert bound == recorded_id
    _post(other, server)
    other.wait_for_timeout(500)
    assert worker.evaluate("() => globalThis.__posted") == []
    _post(recorded, server)
    saves = [
        m["evidence"]
        for m in _posted(worker, 1, recorded)
        if m["evidence"].get("kind") == "network_save"
    ]
    assert len(saves) == 1


def test_real_chrome_nothing_is_captured_while_idle(extension, server):
    context, worker = extension
    page = context.new_page()
    page.goto(server + "/form")
    _post(page, server)
    page.wait_for_timeout(500)
    assert worker.evaluate("() => globalThis.__posted") == []
    assert worker.evaluate("() => __openadaptExtensionBackground.queued") == []


def test_real_chrome_withheld_subtree_leaf_never_reaches_native_disk(
    tmp_path, extension, server
):
    """Real Chrome -> extension redactor -> native host write.

    A credential inside a withheld JSON subtree that is also copied into an
    ordinary field must not be written to disk: the extension drops the save.
    An ordinary save in the same session is still stored.
    """

    import struct
    import subprocess
    import sys

    from openadapt_flow.extension_evidence import EVIDENCE_FILE, SCHEMA

    leaf = "".join(["synthetic", "Leaf", "Credential"])
    context, worker = extension
    page = context.new_page()
    page.goto(server + "/form")
    worker.evaluate("() => __openadaptExtensionBackground.setRecording(true)")
    page.evaluate(
        """async ([base, leaf]) => {
          const post = (body) => fetch(base + '/save', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body),
          });
          await post({auth: {value: leaf}, note: leaf});
          await post({note: 'ordinary browser note'});
        }""",
        [server, leaf],
    )
    posted = _posted(worker, 1, page)
    page.wait_for_timeout(300)
    posted = worker.evaluate("() => globalThis.__posted")
    records = [
        m["evidence"] for m in posted if m["evidence"].get("kind") == "network_save"
    ]
    payload = b""
    for record in records:
        data = json.dumps(
            {"type": "EXTENSION_EVIDENCE", "schema": SCHEMA, "evidence": record}
        ).encode("utf-8")
        payload += struct.pack("<I", len(data)) + data
    host = EXT / "native_host" / "openadapt_extension_host.py"
    done = subprocess.run(
        [sys.executable, str(host), "--recording", str(tmp_path / "rec")],
        input=payload,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    stored = (tmp_path / "rec" / EVIDENCE_FILE).read_text(encoding="utf-8")
    assert "ordinary browser note" in stored
    assert leaf not in stored
    assert leaf not in json.dumps(posted)


def _kinds(worker) -> list[str]:
    return [
        m["evidence"].get("kind")
        for m in worker.evaluate("() => globalThis.__posted")
        if m.get("evidence")
    ]


def _popup_ids(worker) -> list[int]:
    return [
        p["childTabId"]
        for p in worker.evaluate("() => __openadaptExtensionBackground.trackedPopups")
    ]


def _use_page(page) -> None:
    """Type into and save from `page`, as a user would."""
    page.evaluate(
        "() => { document.body.insertAdjacentHTML('beforeend', '<input id=f>'); }"
    )
    page.click("#f")
    page.type("#f", "hi")
    page.evaluate("() => fetch('/api/send', {method: 'POST', body: '{}'})")


def _record(context, worker, server):
    recorded = context.new_page()
    recorded.goto(server + "/form")
    recorded_id = _tab_id(worker, server + "/form")
    bound = worker.evaluate(
        "(id) => __openadaptExtensionBackground.setRecording(true, id)", recorded_id
    )
    assert bound == recorded_id
    return recorded


def test_real_chrome_new_tab_from_the_recorded_tab_is_not_captured(extension, server):
    """Ctrl+T while recording: Chrome gives the new tab the recorded tab as
    opener and hides its new-tab page's URL; the webmail typed into it next is
    the user's own and never leaves the browser."""
    context, worker = extension
    recorded = _record(context, worker, server)
    cdp = context.new_cdp_session(recorded)
    with context.expect_page() as opened:
        cdp.send("Target.createTarget", {"url": "chrome://newtab/"})
    new_tab = opened.value
    new_tab.wait_for_timeout(500)
    assert _popup_ids(worker) == []
    port = server.rsplit(":", 1)[1]
    new_tab.goto(f"http://mail.example.test:{port}/inbox")
    _use_page(new_tab)
    new_tab.wait_for_timeout(800)
    assert _popup_ids(worker) == []
    assert _kinds(worker) == []


_OPENS = {
    "with_url": "(url) => { window.open(url); }",
    "blank_then_opener_navigates": "() => { window.__popup = window.open(); }",
    # No window.opener: the page names the recorded page as its referrer.
    "noopener": "(url) => { window.open(url, '_blank', 'noopener'); }",
    "target_blank_link": """(url) => {
      const a = document.createElement('a');
      a.href = url;
      a.target = '_blank';
      document.body.appendChild(a);
      a.click();
    }""",
}


@pytest.mark.parametrize("cross_origin", [False, True], ids=["same_origin", "sso"])
@pytest.mark.parametrize("how", list(_OPENS))
def test_real_chrome_page_opened_popup_is_still_captured(
    extension, server, how, cross_origin
):
    context, worker = extension
    recorded = _record(context, worker, server)
    recorded.bring_to_front()
    blank = how == "blank_then_opener_navigates"
    # A sign-in popup on another site gets only the recorded page's origin as
    # its referrer.
    port = server.rsplit(":", 1)[1]
    target = f"http://mail.example.test:{port}" if cross_origin else server
    with context.expect_page() as opened:
        recorded.evaluate(_OPENS[how], target + "/popup")
    popup = opened.value
    if blank:
        recorded.wait_for_timeout(300)
        recorded.evaluate(
            "(url) => { window.__popup.location = url; }", target + "/popup"
        )
        popup.wait_for_url("**/popup")
    popup.wait_for_load_state()
    if cross_origin and how in ("noopener", "target_blank_link"):
        assert popup.evaluate("() => document.referrer") == server + "/"
    _use_page(popup)
    for _ in range(50):
        if "network_save" in _kinds(worker):
            break
        popup.wait_for_timeout(100)
    assert len(_popup_ids(worker)) == 1
    assert "network_save" in _kinds(worker)


def test_real_chrome_form_posted_into_a_blank_popup_is_captured(extension, server):
    """A form posted into a blank named popup: the post is the popup's first
    request, made before its page can show it has an opener."""
    context, worker = extension
    recorded = _record(context, worker, server)
    recorded.bring_to_front()
    with context.expect_page() as opened:
        recorded.evaluate("() => { window.open('', 'pay'); }")
    popup = opened.value
    recorded.wait_for_timeout(300)
    recorded.evaluate(
        """(url) => {
          const form = document.createElement('form');
          form.method = 'POST';
          form.action = url;
          form.target = 'pay';
          form.innerHTML = '<input name=amount value=7>';
          document.body.appendChild(form);
          form.submit();
        }""",
        server + "/api/pay",
    )
    popup.wait_for_url("**/api/pay")
    for _ in range(50):
        if "network_save" in _kinds(worker):
            break
        popup.wait_for_timeout(100)
    saves = [
        m["evidence"]
        for m in worker.evaluate("() => globalThis.__posted")
        if m["evidence"].get("kind") == "network_save"
    ]
    assert [s["url"] for s in saves] == [server + "/api/pay"]
    assert len(_popup_ids(worker)) == 1


def test_real_chrome_web_tab_the_browser_opens_is_not_captured(extension, server):
    """A bookmark or Alt+Enter while recording: Chrome names the web page and
    gives the recorded tab as opener, but the page has no window.opener and no
    referrer; the webmail it shows never leaves the browser."""
    context, worker = extension
    recorded = _record(context, worker, server)
    recorded.bring_to_front()
    port = server.rsplit(":", 1)[1]
    cdp = context.new_cdp_session(recorded)
    with context.expect_page() as opened:
        cdp.send("Target.createTarget", {"url": f"http://mail.example.test:{port}/"})
    inbox = opened.value
    inbox.wait_for_load_state()
    assert inbox.evaluate("() => [window.opener, document.referrer]") == [None, ""]
    _use_page(inbox)
    inbox.wait_for_timeout(800)
    assert _popup_ids(worker) == []
    assert _kinds(worker) == []


def test_real_chrome_popup_that_goes_to_a_new_tab_page_is_evicted(extension, server):
    """A popup navigated to its new-tab page (whose URL Chrome hides), then to
    webmail: the webmail is the user's own and never leaves the browser."""
    context, worker = extension
    recorded = _record(context, worker, server)
    recorded.bring_to_front()
    with context.expect_page() as opened:
        recorded.evaluate("(url) => { window.open(url); }", server + "/popup")
    popup = opened.value
    popup.wait_for_load_state()
    for _ in range(50):
        if _popup_ids(worker):
            break
        popup.wait_for_timeout(100)
    assert len(_popup_ids(worker)) == 1
    popup.goto("chrome://newtab/")
    popup.wait_for_timeout(500)
    assert _popup_ids(worker) == []
    port = server.rsplit(":", 1)[1]
    popup.goto(f"http://mail.example.test:{port}/inbox")
    _use_page(popup)
    popup.wait_for_timeout(800)
    assert _popup_ids(worker) == []
    assert _kinds(worker) == []


def test_real_chrome_save_that_finishes_during_popup_admission_is_kept(
    extension, server
):
    """A form posted into a blank named popup streams its page: the popup is
    admitted on that page while the POST is still loading, and the POST
    completes while the opener lookup is slow. The save is still sent."""
    context, worker = extension
    recorded = _record(context, worker, server)
    recorded.bring_to_front()
    worker.evaluate(
        """() => {
          const get = chrome.tabs.get.bind(chrome.tabs);
          chrome.tabs.get = (id) =>
            new Promise((r) => setTimeout(r, 1500)).then(() => get(id));
        }"""
    )
    with context.expect_page() as opened:
        recorded.evaluate("() => { window.open('', 'pay'); }")
    popup = opened.value
    recorded.wait_for_timeout(300)
    recorded.evaluate(
        """(url) => {
          const form = document.createElement('form');
          form.method = 'POST';
          form.action = url;
          form.target = 'pay';
          form.innerHTML = '<input name=amount value=7>';
          document.body.appendChild(form);
          form.submit();
        }""",
        server + "/api/stream",
    )
    popup.wait_for_url("**/api/stream")
    for _ in range(50):
        if "network_save" in _kinds(worker):
            break
        popup.wait_for_timeout(100)
    saves = [
        m["evidence"]
        for m in worker.evaluate("() => globalThis.__posted")
        if m["evidence"].get("kind") == "network_save"
    ]
    assert [s["url"] for s in saves] == [server + "/api/stream"]
    assert len(_popup_ids(worker)) == 1
