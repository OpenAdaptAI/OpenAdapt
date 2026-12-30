"""The offline receipt page: ``openadapt.seal_view`` and the viewer it ships.

The fixtures are a real quickstart run's files (tests/fixtures/seal_view).
The browser tests open the written page from ``file://`` in Chromium and
check what a reader sees: the signature verifies over the embedded report, a
changed copy does not, and the page asks the network for nothing. They run
where Playwright and its Chromium are installed (the seal-view job in
packages.yml sets OPENADAPT_SEAL_VIEW_BROWSER=1, which makes a missing
browser a failure instead of a skip).
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import shutil
from pathlib import Path

import pytest

from openadapt import seal_view
from openadapt.seal_view import (
    DATA_SLOT,
    SealViewError,
    render_page,
    report_graph,
    viewer_template,
    write_seal_page,
)

FIXTURES = Path(__file__).parent / "fixtures" / "seal_view"
SIZE_SNAPSHOT = Path(__file__).parent / "snapshots" / "seal_viewer_size.json"
KEYS = json.loads((FIXTURES / "keys.json").read_text(encoding="utf-8"))
PROGRAM = json.loads((FIXTURES / "program.json").read_text(encoding="utf-8"))


@pytest.fixture()
def runs(tmp_path) -> Path:
    for name in ("run-1", "run-broken"):
        shutil.copytree(FIXTURES / name, tmp_path / name)
    return tmp_path


def _page(run_dir: Path, **kwargs) -> Path:
    kwargs.setdefault("program", PROGRAM)
    return write_seal_page(
        run_dir,
        keys=KEYS,
        about={"app": "MockMed, a synthetic clinic app", "job": "Add a triage note"},
        **kwargs,
    )


def _data(page: Path) -> dict:
    html = page.read_text(encoding="utf-8")
    start = html.index('<script type="application/json" id="seal-data">')
    start = html.index(">", start) + 1
    return json.loads(html[start : html.index("</script>", start)])


# ---------------------------------------------------------------------------
# The page and its data
# ---------------------------------------------------------------------------


def test_only_this_computers_own_key_is_labelled_this_computer(runs):
    """A --keys registry the caller supplied is a pinned key, never "this computer"."""
    assert "signer" not in _data(_page(runs / "run-1"))["host"]


def test_the_viewer_ships_in_the_package_with_a_slot_and_no_network():
    html = viewer_template()
    assert html.count(DATA_SLOT) == 1
    # The page's own policy allows no requests at all.
    assert "default-src 'none'" in html
    for remote in ("<script src", "<link", "@import", "fonts.googleapis", "cdn."):
        assert remote not in html, remote


def test_the_viewer_size_matches_its_snapshot_and_budget():
    """The shipped viewer's size, measured. A change updates the snapshot.

    UPDATE_SNAPSHOTS=1 rewrites it; the budget is packages/seal-view's
    VIEWER_BUDGET, and growing it is a decision for the pull request.
    """

    raw = viewer_template().encode("utf-8")
    measured = {
        "bytes": len(raw),
        "gzip_bytes": len(gzip.compress(raw, compresslevel=9, mtime=0)),
        "budget_bytes": 270_336,
    }
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SIZE_SNAPSHOT.write_text(
            json.dumps(measured, indent=2) + "\n", encoding="utf-8"
        )
    assert measured == json.loads(SIZE_SNAPSHOT.read_text(encoding="utf-8"))
    assert measured["bytes"] <= measured["budget_bytes"]
    build = (
        Path(__file__).parents[1] / "packages" / "seal-view" / "scripts" / "build.mjs"
    )
    assert f"VIEWER_BUDGET = {measured['budget_bytes']:_}" in build.read_text(
        encoding="utf-8"
    )


def test_the_page_embeds_the_exact_files(runs):
    page = _page(runs / "run-1")
    assert page == runs / "run-1" / "seal.html"
    data = _data(page)
    report = (runs / "run-1" / "report.json").read_bytes()
    assert base64.b64decode(data["report_b64"]) == report
    assert data["seal_text"] == (runs / "run-1" / "seal.json").read_text(
        encoding="utf-8"
    )
    assert data["anchor_text"] is None and data["tsa_text"] is None
    assert data["keys"] == KEYS
    assert (
        data["program"]["spec"]["bundle"]["provenance"]["content_digest"]
        == (json.loads(report)["bundle_content_digest"])
    )
    assert data["host"]["files"] == ["report.json", "seal.json"]
    # The bundle's own graph, not the fallback built from the report.
    assert data["program"]["spec"] == PROGRAM


def test_a_page_checked_against_this_computers_key_says_so(runs, monkeypatch):
    # A seal.html forwarded to someone else must not read as third-party proof.
    monkeypatch.setattr(seal_view, "local_keys", lambda home=None: KEYS)
    data = _data(
        write_seal_page(runs / "run-1", program=PROGRAM, about={"app": "MockMed"})
    )
    assert data["keys"] == KEYS
    assert data["host"]["trustWords"] == "checked against this computer's signing key"


def test_a_synthetic_page_on_an_older_flow_never_opens_this_computers_key(
    runs, monkeypatch
):
    # Flow 4.2.0 has no demo_signer_for: the page pins nothing rather than
    # trusting this computer's Seal key for a demo receipt.
    from openadapt_flow import offline_seal

    monkeypatch.delattr(offline_seal, "demo_signer_for", raising=False)

    def local_keys(home=None):
        raise AssertionError("opened this computer's Seal key")

    monkeypatch.setattr(seal_view, "local_keys", local_keys)
    data = _data(
        write_seal_page(
            runs / "run-1", program=PROGRAM, about={"app": "MockMed"}, synthetic=True
        )
    )
    assert data["keys"] == []


def test_witness_files_are_embedded_only_when_the_run_has_them(runs):
    (runs / "run-1" / "seal.anchor.json").write_text("{}", encoding="utf-8")
    data = _data(_page(runs / "run-1"))
    assert data["anchor_text"] == "{}"
    assert data["tsa_text"] is None
    assert "seal.anchor.json" in data["host"]["files"]


def test_no_text_in_the_data_can_end_its_script_element():
    html = render_page(
        {"seal_text": "</script><script>alert(1)</script>"},
        template=f"<body>{DATA_SLOT}</body>",
    )
    assert html.count("</script>") == 1
    assert "\\u003c/script>" in html


def test_a_run_without_a_seal_has_no_page(runs):
    (runs / "run-1" / "seal.json").unlink()
    with pytest.raises(SealViewError, match="no seal.json"):
        _page(runs / "run-1")


def test_a_program_from_another_bundle_is_not_used(runs):
    other = json.loads(json.dumps(PROGRAM))
    other["bundle"]["provenance"]["content_digest"] = "0" * 64
    # No bundle next to the run: the program is the report's own steps.
    data = _data(_page(runs / "run-1", program=other))
    spec = data["program"]["spec"]
    assert [n["title"] for n in spec["nodes"]][:2] == [
        "click 'Open'",
        "click 'New Encounter'",
    ]
    assert (
        spec["bundle"]["provenance"]["content_digest"]
        == PROGRAM["bundle"]["provenance"]["content_digest"]
    )


def test_the_report_graph_follows_the_runs_steps():
    report = json.loads((FIXTURES / "run-broken" / "report.json").read_bytes())
    spec = report_graph(report)
    assert [n["kind"] for n in spec["nodes"]] == ["action"] * 6 + ["terminal"]
    assert [e["source"] for e in spec["edges"]] == [n["id"] for n in spec["nodes"][:-1]]


def test_seal_view_writes_a_page_per_sealed_run(runs, monkeypatch):
    from click.testing import CliRunner

    from openadapt import cli

    opened = []
    monkeypatch.setattr(seal_view, "open_page", lambda page: opened.append(page))
    keys = runs / "keys.json"
    keys.write_text(json.dumps(KEYS), encoding="utf-8")
    monkeypatch.setattr(seal_view, "find_program", lambda *a, **k: PROGRAM)
    result = CliRunner().invoke(
        cli.main, ["seal", "view", str(runs), "--keys", str(keys), "--no-open"]
    )
    assert result.exit_code == 0, result.output
    assert (runs / "run-1" / "seal.html").is_file()
    assert (runs / "run-broken" / "seal.html").is_file()
    assert f"Seal: {runs / 'run-1' / 'seal.html'}" in result.output
    assert opened == []


def test_seal_view_refuses_a_folder_with_no_sealed_run(tmp_path):
    from click.testing import CliRunner

    from openadapt import cli

    result = CliRunner().invoke(cli.main, ["seal", "view", str(tmp_path)])
    assert result.exit_code == 1
    assert "no sealed run" in result.output


# ---------------------------------------------------------------------------
# In a browser, from file://
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def browser():
    required = os.environ.get("OPENADAPT_SEAL_VIEW_BROWSER") == "1"
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        if required:
            raise
        pytest.skip("Playwright is not installed")
    with sync_playwright() as p:
        try:
            chromium = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser on this machine
            if required:
                raise
            pytest.skip(f"no Chromium for Playwright: {exc}")
        yield chromium
        chromium.close()


class Reader:
    """One page open from file://, with every request it makes recorded."""

    def __init__(self, browser, page_path: Path, *, reduced: bool = False) -> None:
        self.uri = page_path.resolve().as_uri()
        self.context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            reduced_motion="reduce" if reduced else "no-preference",
        )
        self.page = self.context.new_page()
        self.requests: list[str] = []
        self.errors: list[str] = []
        self.page.on("request", lambda r: self.requests.append(r.url))
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.goto(self.uri)

    def verdict(self, starts: str, timeout: float = 15_000) -> str:
        box = self.page.locator("[data-verdict]")
        box.filter(has_text=starts).wait_for(timeout=timeout)
        return box.inner_text()

    def outside(self) -> list[str]:
        return [url for url in self.requests if url != self.uri]

    def close(self) -> None:
        self.context.close()


def test_the_page_verifies_the_quickstarts_real_seal(browser, runs):
    reader = Reader(browser, _page(runs / "run-1"))
    try:
        text = reader.verdict("Valid")
        assert (
            "checked against this computer's signing key" not in text
        )  # keys were given
        signer = reader.page.locator("[data-signer]")
        assert signer.get_attribute("data-signer") == "signed"
        # The keys were given by the caller: a pinned key, never "this computer".
        assert "Signed by a pinned key" in signer.inner_text()
        # The format is in the Raw tab, not the headline.
        assert "older format" not in signer.inner_text().lower()
        reader.page.locator("[data-tab='raw']").click()
        fmt = reader.page.locator("[data-format]").inner_text()
        assert fmt == "Format: local-seal/v1, still verifies"
        reader.page.locator("[data-tab='summary']").click()
        assert reader.page.locator("h1").inner_text() == "Saved and checked"
        stats = reader.page.locator("dl").inner_text()
        assert "6/6" in stats and "2/2" in stats
        # The iris and the rings are drawn from the report.
        assert reader.page.locator("[data-step]").count() >= 6
        # The full program map is on the page.
        assert reader.page.locator(".opg-node").count() >= 6
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_try_changing_it_flips_a_copy_and_restore_verifies_again(browser, runs):
    reader = Reader(browser, _page(runs / "run-1"))
    try:
        reader.verdict("Valid")
        # No separate tamper panel: one click changes a copy and checks it.
        assert reader.page.locator("#seal-tamper").count() == 0
        reader.page.get_by_role("button", name="Try changing it").click()
        assert "subject_mismatch" in reader.verdict("Fails")
        changed = reader.page.locator("[data-changed]")
        # A host's own tests can find the change demo and the signer line.
        assert changed.get_attribute("data-testid") == "receipt-demo"
        assert reader.page.locator("[data-testid='receipt-signer']").count() == 1
        text = changed.inner_text()
        assert "execution_outcome" in text and "VERIFIED" in text and "HALTED" in text
        assert "→" in text
        assert (
            "This changed copy fails: outcome VERIFIED → HALTED. The receipt no longer matches."
            in text
        )
        assert (
            "The published files are unchanged; this was a copy in your browser" in text
        )
        signer = reader.page.locator("[data-signer]").inner_text()
        assert signer.startswith("Not verified")
        # The other two changes appear only after "Try another change".
        assert not reader.page.locator("#receipt-changes").is_visible()
        reader.page.get_by_role("button", name="Try another change").click()
        another = reader.page.get_by_role("group", name="Other changes")
        assert another.get_by_role("button").count() == 2
        another.get_by_role("button", name="Change the outcome in the receipt").click()
        assert "bad_signature" in reader.verdict("Fails. The Ed25519")
        reader.page.get_by_role("button", name="Restore", exact=True).click()
        reader.verdict("Valid")
        assert reader.page.locator("[data-changed]").count() == 0
        # Verify checks the originals.
        reader.page.get_by_role("button", name="Verify", exact=True).click()
        reader.verdict("Valid")
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_a_report_changed_on_disk_fails_when_the_page_opens(browser, runs):
    report = runs / "run-1" / "report.json"
    report.write_bytes(
        report.read_bytes().replace(b'"model_calls": 0', b'"model_calls": 1', 1)
    )
    reader = Reader(browser, _page(runs / "run-1"))
    try:
        assert "subject_mismatch" in reader.verdict("Fails")
        assert reader.outside() == []
    finally:
        reader.close()


def test_the_stopped_run_verifies_and_replays_to_the_stop(browser, runs):
    reader = Reader(browser, _page(runs / "run-broken"), reduced=True)
    try:
        reader.verdict("Valid")
        assert reader.page.locator("h1").inner_text() == "Stopped for a person to check"
        assert "1 failed" in reader.page.locator("dl").inner_text()
        reader.page.get_by_role("button", name="Next highlight").click()
        line = reader.page.locator("p[data-step]").first
        # The stop is the last highlight; step through to it.
        for _ in range(6):
            if line.inner_text().upper().startswith("STEP 6 OF 6"):
                break
            reader.page.get_by_role("button", name="Next highlight").click()
        assert line.inner_text().upper().startswith("STEP 6 OF 6")
        # The map follows the replay.
        selected = reader.page.locator(".opg-node[data-selected]").first
        assert "Click Save Encounter" in (selected.get_attribute("aria-label") or "")
        assert reader.outside() == []
    finally:
        reader.close()


@pytest.mark.parametrize("width", [375, 1440])
def test_the_map_card_names_the_step_and_has_no_back_button(browser, runs, width):
    page_path = _page(runs / "run-1")
    context = browser.new_context(
        viewport={"width": width, "height": 900}, reduced_motion="reduce"
    )
    page = context.new_page()
    try:
        page.goto(page_path.resolve().as_uri())
        page.locator("[data-verdict='valid']").wait_for(timeout=15_000)
        if width < 900:
            page.locator("[data-tab='program']").click()
        page.locator(".opg-node", has_text="Click Save Encounter").first.click()
        card = page.locator("[data-seal-card]")
        card.wait_for()
        assert "This is the step the receipt certifies" in card.text_content()
        assert "2 of 2 record checks confirmed · signature valid" in card.inner_text()
        assert card.get_by_role("button").count() == 0
        assert page.get_by_role("button", name="Back to the Seal").count() == 0
        assert page.get_by_text("Back to the", exact=False).count() == 0
    finally:
        context.close()


@pytest.mark.parametrize("width", [320, 1920])
def test_buttons_wrap_inside_their_card(browser, runs, width):
    page_path = _page(runs / "run-1")
    context = browser.new_context(
        viewport={"width": width, "height": 900}, reduced_motion="reduce"
    )
    page = context.new_page()
    try:
        page.goto(page_path.resolve().as_uri())
        page.locator("[data-verdict='valid']").wait_for(timeout=15_000)
        page.get_by_role("button", name="Try changing it").click()
        page.locator("[data-verdict='fails']").wait_for(timeout=15_000)
        page.get_by_role("button", name="Try another change").click()
        if width < 900:
            page.locator("[data-tab='program']").click()
        page.locator(".opg-node", has_text="Click Save Encounter").first.click()
        page.locator("[data-seal-card]").wait_for()
        overflow = page.evaluate(
            """() => {
                const out = []
                const check = (button, box) => {
                    const b = button.getBoundingClientRect(), c = box.getBoundingClientRect()
                    if (b.left < c.left - 0.5 || b.right > c.right + 0.5) out.push(button.textContent)
                }
                for (const box of document.querySelectorAll('[data-seal-card], [data-changed]'))
                    for (const b of box.querySelectorAll('button, a')) check(b, box)
                return out
            }"""
        )
        assert overflow == []
        assert page.evaluate("document.documentElement.scrollWidth") <= width
    finally:
        context.close()


@pytest.mark.parametrize("activation", ["pointer", "keyboard"])
def test_an_explicit_current_step_pick_seeks_but_following_does_not(
    browser, runs, activation
):
    reader = Reader(browser, _page(runs / "run-1"), reduced=True)
    try:
        reader.verdict("Valid")
        reader.page.get_by_role("button", name="Next highlight").click()
        position = reader.page.locator('input[type="range"]').first
        end = position.get_attribute("max")
        assert end is not None
        position.fill(end)
        # Following this host-driven playhead must not seek back to the start
        # of the same step through the selection callback.
        reader.page.wait_for_timeout(100)
        assert position.input_value() == end
        current = reader.page.locator(".opg-node[data-selected]").first
        assert "Click Save Encounter" in (current.get_attribute("aria-label") or "")
        line = reader.page.locator("p[data-step]").first.inner_text()
        if activation == "keyboard":
            current.focus()
            current.press("Enter")
        else:
            current.click()
        # The same node id now comes from a person. It seeks the start of that
        # step rather than being mistaken for automatic playhead following.
        reader.page.wait_for_function(
            "end => Number(document.querySelector('input[type=range]').value) < Number(end)",
            arg=end,
            timeout=2_000,
        )
        assert reader.page.locator("p[data-step]").first.inner_text() == line
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_a_page_with_no_run_says_how_to_make_one(browser, tmp_path):
    empty = tmp_path / "seal.html"
    empty.write_text(viewer_template(), encoding="utf-8")
    reader = Reader(browser, empty)
    try:
        reader.page.get_by_text("openadapt receipt view RUN_FOLDER").first.wait_for()
        assert reader.outside() == []
    finally:
        reader.close()


def test_a_link_can_open_one_steps_evidence(browser, runs):
    """The fragment keeps the tab and the step: #step=6 opens step 6's evidence."""
    page_path = _page(runs / "run-broken")
    reader = Reader(browser, page_path, reduced=True)
    try:
        reader.page.goto(reader.uri + "#step=6")
        reader.verdict("Valid")
        tab = reader.page.locator("[data-tab='evidence']")
        assert tab.get_attribute("aria-selected") == "true"
        panel = reader.page.locator("#seal-panel-evidence")
        assert "Step 6 of 6".upper() in panel.inner_text().upper()
        assert "Click Save Encounter" in panel.inner_text()
        # A failed read-back says so; it never reads as found.
        assert "not exactly 1" in panel.inner_text()
        # The next step from the list moves the fragment with it.
        reader.page.locator("[data-tab='steps']").click()
        reader.page.locator("[data-row='2']").click()
        reader.page.wait_for_function(
            "() => location.hash === '#tab=evidence&step=3'", timeout=2_000
        )
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_the_tabs_and_the_steps_take_the_keyboard(browser, runs):
    reader = Reader(browser, _page(runs / "run-1"), reduced=True)
    try:
        reader.verdict("Valid")
        summary = reader.page.locator("[data-tab='summary']")
        summary.focus()
        summary.press("ArrowRight")
        steps = reader.page.locator("[data-tab='steps']")
        assert steps.get_attribute("aria-selected") == "true"
        assert reader.page.evaluate("document.activeElement.dataset.tab") == "steps"
        first = reader.page.locator("[data-row='0']")
        first.focus()
        reader.page.keyboard.press("ArrowDown")
        reader.page.keyboard.press("ArrowDown")
        assert reader.page.evaluate("document.activeElement.dataset.row") == "2"
        reader.page.wait_for_function(
            "() => location.hash === '#tab=steps&step=3'", timeout=2_000
        )
        reader.page.keyboard.press("Enter")
        assert (
            reader.page.locator("[data-tab='evidence']").get_attribute("aria-selected")
            == "true"
        )
        # j and k step through the run from anywhere but a field.
        reader.page.locator("body").press("j")
        reader.page.wait_for_function(
            "() => location.hash === '#tab=evidence&step=4'", timeout=2_000
        )
        assert reader.errors == []
    finally:
        reader.close()


def test_the_theme_follows_the_system_and_the_switch(browser, runs):
    page_path = _page(runs / "run-1")
    context = browser.new_context(
        viewport={"width": 1280, "height": 900}, color_scheme="light"
    )
    page = context.new_page()
    try:
        page.goto(page_path.resolve().as_uri())
        page.locator("[data-verdict='valid']").wait_for(timeout=15_000)
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        page.get_by_role("button", name="Switch to the dark theme").click()
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        page.reload()
        page.locator("[data-verdict='valid']").wait_for(timeout=15_000)
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    finally:
        context.close()


def test_a_phone_gets_one_column_with_the_map_as_a_tab(browser, runs):
    page_path = _page(runs / "run-1")
    context = browser.new_context(
        viewport={"width": 375, "height": 812}, reduced_motion="reduce"
    )
    page = context.new_page()
    requests: list[str] = []
    page.on("request", lambda r: requests.append(r.url))
    try:
        page.goto(page_path.resolve().as_uri())
        page.locator("[data-verdict='valid']").wait_for(timeout=15_000)
        assert page.evaluate("document.documentElement.scrollWidth") <= 375
        assert page.locator(".opg-node").count() == 0
        page.locator("[data-tab='program']").click()
        page.locator(".opg-node").first.wait_for()
        assert page.locator(".opg-node").count() >= 6
        # The verdict stays in view on every tab.
        assert "Signature valid" in page.get_by_role("status").first.inner_text()
        assert [u for u in requests if not u.startswith("file:")] == []
    finally:
        context.close()


def _with_receipt(run_dir: Path, home: Path, **kwargs) -> dict:
    """Sign the run's receipt (record/run/v1) with a throwaway key under ``home``.

    Returns a registry that names the key's role: a supplied older Seal
    registry names none, so the page never calls its keys this computer's."""
    pytest.importorskip("openadapt_flow.receipt_record")
    from openadapt_flow.offline_seal import public_key_entry, signer_for
    from openadapt_flow.receipt_record import write_receipt_record

    # The fixture's legacy Seal is another key's, which a receipt writer now
    # refuses to sign beside; set it aside, as a run an older version wrote
    # its receipt into, so the page still shows the two apart.
    seal = run_dir / "seal.json"
    legacy = seal.read_bytes() if seal.exists() else None
    seal.unlink(missing_ok=True)
    try:
        write_receipt_record(run_dir, signer=signer_for(home), home=home, **kwargs)
    finally:
        if legacy is not None:
            seal.write_bytes(legacy)
    entry = public_key_entry(home)
    return {
        "schema": "openadapt.receipt-keys/v1",
        "keys": [{**entry, "role": "this_computer"}],
    }


def _page_naming_a_job(runs: Path, home: Path) -> Path:
    pytest.importorskip("openadapt_types.job_spec")
    keys = _with_receipt(
        runs / "run-1",
        home,
        job_binding={
            "job_digest": "sha256:" + "ab" * 32,
            "obligation_id": "item-0001",
            "attempt_id": "item-0001-attempt-1",
            "worker_kind": "external_agent",
        },
    )
    return write_seal_page(runs / "run-1", keys=keys, program=PROGRAM)


@pytest.mark.parametrize(
    "ed25519,verdict",
    [
        ("new Promise(() => {})", None),
        ("Promise.reject(new Error('no Ed25519'))", "Fails"),
    ],
)
def test_the_page_shows_no_job_until_the_receipt_verifies(
    browser, runs, tmp_path, ed25519, verdict
):
    """The browser's Ed25519 check never answers, or isn't there."""
    page = _page_naming_a_job(runs, tmp_path / "home")
    context = browser.new_context(reduced_motion="reduce")
    try:
        context.add_init_script(
            "const real = SubtleCrypto.prototype.importKey;"
            "SubtleCrypto.prototype.importKey = function (f, d, alg, ...rest) {"
            "  if ((alg?.name ?? alg) !== 'Ed25519')"
            "    return real.call(this, f, d, alg, ...rest);"
            f"  window.asked = true; return {ed25519};"
            "}"
        )
        tab = context.new_page()
        tab.goto(page.resolve().as_uri())
        tab.wait_for_function("window.asked === true")
        box = tab.locator("[data-verdict]")
        if verdict:
            box.filter(has_text=verdict).wait_for(timeout=15_000)
        else:
            assert box.get_attribute("data-verdict") == "pending"
        assert tab.get_by_test_id("receipt-job").count() == 0
        assert "item-0001" not in tab.locator("body").inner_text()
    finally:
        context.close()


def test_the_page_shows_the_job_once_verified_and_not_for_a_changed_copy(
    browser, runs, tmp_path
):
    page = _page_naming_a_job(runs, tmp_path / "home")
    reader = Reader(browser, page)
    try:
        reader.verdict("Valid")
        job = reader.page.get_by_test_id("receipt-job")
        text = job.inner_text()
        for shown in ("Job and worker", "An outside AI agent", "item-0001", "ab" * 6):
            assert shown in text
        assert "external_agent" not in text
        if shots := os.environ.get("JOB_SHOT"):
            job.scroll_into_view_if_needed()
            reader.page.screenshot(path=shots)
        reader.page.get_by_role("button", name="Try changing it").click()
        reader.verdict("Fails")
        assert job.count() == 0
    finally:
        reader.close()


def test_the_page_checks_the_receipt_first(browser, runs, tmp_path):
    keys = _with_receipt(runs / "run-1", tmp_path / "home")
    page = write_seal_page(runs / "run-1", keys=keys, program=PROGRAM)
    assert _data(page)["receipt_text"]
    reader = Reader(browser, page)
    try:
        reader.verdict("Valid")
        signer = reader.page.locator("[data-signer]")
        assert signer.inner_text().strip() == "Signed by this computer"
        assert "older format" not in signer.inner_text().lower()
        reader.page.locator("[data-tab='raw']").click()
        assert (
            reader.page.locator("[data-format]").inner_text() == "Format: record/run/v1"
        )
        reader.page.locator("[data-tab='summary']").click()
        # A changed copy of the report no longer matches the receipt.
        reader.page.get_by_role("button", name="Try changing it").click()
        assert "subject_mismatch" in reader.verdict("Fails")
        # The same outcome flipped inside the signed receipt fails its signature.
        reader.page.get_by_role("button", name="Try another change").click()
        reader.page.get_by_role(
            "button", name="Change the outcome in the receipt"
        ).click()
        reader.verdict("Fails")
        assert (
            "changed after it was signed"
            in reader.page.locator("[data-signer]").inner_text()
        )
        reader.page.get_by_role("button", name="Restore", exact=True).click()
        reader.verdict("Valid")
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_a_supplied_older_registry_never_vouches_for_a_receipt(runs, tmp_path):
    from openadapt.seal_view import receipt_registry

    _with_receipt(runs / "run-1", tmp_path / "home")
    assert _data(_page(runs / "run-1"))["receipt_keys"] is None
    assert receipt_registry(KEYS) is None
    assert receipt_registry(KEYS, own=True)["keys"][0]["role"] == "this_computer"


def test_a_receipt_from_an_unpinned_key_is_not_verified(browser, runs, tmp_path):
    _with_receipt(runs / "run-1", tmp_path / "home")
    reader = Reader(
        browser, _page(runs / "run-1")
    )  # the fixture key, not the receipt's
    try:
        reader.verdict("Fails")
        assert reader.page.locator("[data-signer]").inner_text().strip() == (
            "Not verified: unknown signer"
        )
    finally:
        reader.close()


def test_receipt_only_run_renders_and_verifies_without_legacy_seal(
    browser, runs, tmp_path
):
    """#2479: write_seal_page and viewer render a receipt-only run without seal.json."""
    run_dir = runs / "run-1"
    keys = _with_receipt(run_dir, tmp_path / "home")
    (run_dir / "seal.json").unlink()
    page = write_seal_page(run_dir, keys=keys, program=PROGRAM)
    data = _data(page)
    assert data["seal_text"] is None
    assert data["receipt_text"]
    assert "receipt.json" in data["host"]["files"]
    assert "seal.json" not in data["host"]["files"]
    envelope = json.loads(data["receipt_text"])
    receipt_key_id = envelope["signatures"][0]["keyid"]
    receipt_sig_prefix = envelope["signatures"][0]["sig"][:24]

    reader = Reader(browser, page, reduced=True)
    try:
        reader.verdict("Valid")
        assert (
            reader.page.locator("[data-signer]").inner_text().strip()
            == "Signed by this computer"
        )
        reader.page.locator("[data-tab='raw']").click()
        assert (
            reader.page.locator("[data-format]").inner_text() == "Format: record/run/v1"
        )
        raw_text = reader.page.locator("#seal-panel-raw").inner_text()
        assert receipt_key_id in raw_text
        assert receipt_sig_prefix in raw_text
        assert "Started" in raw_text
        assert "Issued" not in raw_text
        assert reader.outside() == []
        assert reader.errors == []
    finally:
        reader.close()


def test_raw_tab_shows_receipt_fields_not_legacy_seal_fields(browser, runs, tmp_path):
    """#2479: under record/run/v1, the Raw tab shows the receipt's own fields, not seal.json's."""
    run_dir = runs / "run-1"
    keys = _with_receipt(run_dir, tmp_path / "home")
    legacy_seal = json.loads((run_dir / "seal.json").read_text(encoding="utf-8"))
    page = write_seal_page(run_dir, keys=keys, program=PROGRAM)
    envelope = json.loads(_data(page)["receipt_text"])
    receipt_key_id = envelope["signatures"][0]["keyid"]
    receipt_sig_prefix = envelope["signatures"][0]["sig"][:24]
    assert receipt_key_id != legacy_seal["key_id"]
    assert receipt_sig_prefix != legacy_seal["signature"][:24]

    reader = Reader(browser, page, reduced=True)
    try:
        reader.verdict("Valid")
        reader.page.locator("[data-tab='raw']").click()
        assert (
            reader.page.locator("[data-format]").inner_text() == "Format: record/run/v1"
        )
        raw_text = reader.page.locator("#seal-panel-raw").inner_text()
        assert receipt_key_id in raw_text
        assert receipt_sig_prefix in raw_text
        assert legacy_seal["key_id"] not in raw_text
        assert legacy_seal["signature"][:24] not in raw_text
        assert reader.errors == []
    finally:
        reader.close()


def test_tampered_receipt_anchor_fails_browser_verification(browser, runs, tmp_path):
    """#2479: receipt.anchor.json is passed to the browser and a bad anchor fails the receipt."""
    run_dir = runs / "run-1"
    keys = _with_receipt(run_dir, tmp_path / "home")
    (run_dir / "receipt.anchor.json").write_text('{"schema":"bad"}', encoding="utf-8")
    page = write_seal_page(run_dir, keys=keys, program=PROGRAM)
    assert _data(page)["receipt_anchor_text"] == '{"schema":"bad"}'

    reader = Reader(browser, page, reduced=True)
    try:
        assert "anchor_malformed" in reader.verdict("Fails")
        assert reader.errors == []
    finally:
        reader.close()
