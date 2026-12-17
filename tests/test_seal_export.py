"""Offline reviewer copy through the public CLI, including optional printing."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner
from test_reviewer_export import _key, _quickstart_run, _sample_run

from openadapt import reviewer_export as reviewer
from openadapt.cli import main
from openadapt.trust_init import init_trust_key, load_public_key


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_REGULATED_LOCK_PATH", str(tmp_path / "lock.json"))
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    for name in (
        "OPENADAPT_SEAL_KEY",
        "OPENADAPT_SEAL_KEY_FILE",
        "OPENADAPT_REGULATED_MODE",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def run(tmp_path):
    init_trust_key(storage="file")
    return _quickstart_run(tmp_path)


def export(run, *args):
    return CliRunner().invoke(main, ["seal", "export", str(run), *args])


@pytest.mark.parametrize("regulated", [True, False])
def test_cli_signed_one_page(tmp_path, run, regulated):
    out = tmp_path / "review" if regulated else run
    options = ["--regulated", "--out", str(out)] if regulated else []
    result = export(run, "--category", "case-review", *options)
    assert result.exit_code == 0, result.output
    key = load_public_key()
    data = (out / reviewer.JSON_NAME).read_bytes()
    page = (out / reviewer.HTML_NAME).read_bytes()
    assert not (out / "reviewer-summary.pdf").exists()
    assert reviewer.check_reviewer_export(page, key).ok
    assert reviewer.check_reviewer_export(data, key).ok
    assert reviewer._json_from(page) == (data, True)
    assert reviewer.check_reviewer_export(page + b" ", key).reason == "not_canonical"
    edited = page.replace(b"0.5in", b"0.3in")
    assert reviewer.check_reviewer_export(edited, key).reason == "not_canonical"
    doc = json.loads(data)
    summary = doc["summary"]
    assert summary["schema"] == "openadapt.reviewer-summary/v1"
    assert summary["task_category"] == "case-review"
    assert str(tmp_path).encode() not in page
    assert b"<script" not in page.lower()
    visible = page.split(b'<section class="payload">')[0].decode()
    for expected in [
        "@page { size: letter; margin: 0.5in; }",
        "@media print",
        ".payload { display: none }",
        "Transaction category",
        "case-review",
        "Execution outcome",
        "VERIFIED",
        "Verification tier",
        "Record reopened",
        "Not recorded",
        "Report SHA-256",
        summary["source"]["timestamp"],
        summary["exported_at"],
        summary["source"]["sha256"],
        summary["signer"]["key_id"],
        summary["signer"]["key_fingerprint"],
        "python -m openadapt.reviewer_export verify reviewer-summary.json --key KEY",
        "Ed25519 signature",
        doc["signature"],
    ]:
        assert expected in visible


def test_earlier_html_still_requires_every_original_byte(run):
    key = _key()
    copy = reviewer.export_reviewer_summary(run, signing_key=key)
    legacy = reviewer._legacy_html(copy.summary, copy.json_bytes).encode()
    assert reviewer.check_reviewer_export(legacy, key.public_key()).ok
    assert not reviewer.check_reviewer_export(
        legacy.replace(b"VERIFIED", b"FAILED", 1), key.public_key()
    ).ok


def test_refuses_without_key_or_on_leak_before_writing(tmp_path, monkeypatch):
    run = _quickstart_run(tmp_path)
    out = tmp_path / "review"
    result = export(run, "--out", str(out))
    assert result.exit_code and "trust init" in result.output
    assert not out.exists()
    init_trust_key(storage="file")
    monkeypatch.setattr(reviewer, "_local_names", lambda: ["device"])
    for label in ("bad/path", "device", "upperCase"):
        result = export(run, "--out", str(out), "--category", label)
        assert result.exit_code and "Export stopped" in result.output
        assert not out.exists()


def test_sample_runs_use_only_demo_key(tmp_path, monkeypatch):
    from openadapt_flow import offline_seal

    signer = _key()
    demo = SimpleNamespace(
        sign=signer.sign, public_raw=signer.public_key().public_bytes_raw
    )
    monkeypatch.setattr(offline_seal, "demo_signer_for", lambda: demo, raising=False)
    source = _sample_run(tmp_path, signer)
    result = export(source, "--regulated")
    assert result.exit_code == 0, result.output
    assert reviewer.check_reviewer_export(
        (source / reviewer.HTML_NAME).read_bytes(), signer.public_key()
    ).ok


@pytest.fixture
def chromium(monkeypatch):
    context = MagicMock()
    monkeypatch.setitem(
        sys.modules,
        "playwright.sync_api",
        SimpleNamespace(sync_playwright=lambda: context),
    )
    return context.__enter__.return_value.chromium


def test_pdf_uses_only_the_canonical_page(run, chromium):
    browser = chromium.launch.return_value
    page = browser.new_page.return_value
    page.pdf.return_value = b"%PDF-test"
    result = export(run, "--pdf")
    assert result.exit_code == 0, result.output
    chromium.launch.assert_called_once_with(headless=True)
    browser.new_page.assert_called_once_with(java_script_enabled=False, offline=True)
    page.set_content.assert_called_once_with(
        (run / reviewer.HTML_NAME).read_bytes().decode()
    )
    page.pdf.assert_called_once_with(format="Letter", print_background=True)
    browser.close.assert_called_once()
    assert (run / "reviewer-summary.pdf").read_bytes() == b"%PDF-test"


@pytest.mark.parametrize("missing", ["playwright", "browser", "printing"])
def test_optional_pdf_failure_keeps_signed_files(run, chromium, monkeypatch, missing):
    if missing == "playwright":
        monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    elif missing == "browser":
        chromium.launch.side_effect = RuntimeError("browser missing")
    else:
        chromium.launch.return_value.new_page.return_value.pdf.side_effect = (
            RuntimeError("print failed")
        )
    result = export(run, "--pdf")
    assert result.exit_code != 0
    assert (
        "playwright install chromium" in result.output
        and "print to PDF" in result.output
    )
    assert not (run / "reviewer-summary.pdf").exists()
    for name in (reviewer.JSON_NAME, reviewer.HTML_NAME):
        assert reviewer.check_reviewer_export(
            (run / name).read_bytes(), load_public_key()
        ).ok
