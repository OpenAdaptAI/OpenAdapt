"""Reviewer copies: built from an allow-list, checked offline against keys you trust.

Every test runs with real sockets blocked, so a lookup or upload the export or
the check tried would fail the test instead of reaching a network.
"""

from __future__ import annotations

import ast
import base64
import getpass
import hashlib
import json
import platform
import socket
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import openadapt
from openadapt import reviewer_export
from openadapt.quickstart.seal_link import REVIEWER_DIR, read_card, write_reviewer_copy
from openadapt.reviewer_export import (
    FOOTER,
    HTML_NAME,
    JSON_NAME,
    ReviewerExportError,
    check_reviewer_export,
    export_reviewer_summary,
    verify_reviewer_export,
)
from openadapt.wrap_sdk import WrapOutcome, _build_receipt

ALICE_PATH = "/Users/alice/Documents/patients/PT-104.json"
PATIENT = "PT-104"
PATIENT_NAME = "Jane Doe"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Any socket the code opens, or name it looks up, fails the test."""
    attempts: list[str] = []

    def refuse(*_args, **_kwargs):
        attempts.append("network")
        raise AssertionError("the reviewer export tried to use the network")

    class NoSocket(socket.socket):
        def __init__(self, *args, **kwargs):
            refuse()

    monkeypatch.setattr(socket, "socket", NoSocket)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "gethostbyname", refuse)
    yield attempts
    assert attempts == []


@pytest.fixture(autouse=True)
def _no_trust_key(tmp_path, monkeypatch):
    """No test reads the real ``openadapt trust init`` key."""
    monkeypatch.setenv("OPENADAPT_TRUST_DIR", str(tmp_path / "no-trust"))
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "seal"))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)
    monkeypatch.setattr("openadapt.wrap_sdk._default_signing_key", lambda: None)


def _key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def _pub_hex(key: Ed25519PrivateKey) -> str:
    return (
        key.public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        .hex()
    )


def _receipt(key=None, checked_how="reopened", **extra):
    return _build_receipt(
        outcome=WrapOutcome.CONFIRMED,
        checked_how=checked_how,
        action=extra.pop("action", "save_chart_note"),
        request_key=extra.pop("request_key", "rk-1"),
        arguments_sha256="a" * 64,
        dispatched=True,
        identity=extra.pop("identity", {"patient_id": PATIENT}),
        declared_by=extra.pop("declared_by", {"patient_id": "caller"}),
        reason=extra.pop("reason", ""),
        signing_key=key,
    )


# -- verifies offline against an independent key ------------------------------


def test_valid_copy_verifies_against_independent_key_with_network_blocked(tmp_path):
    signer = _key()
    export = export_reviewer_summary(
        _receipt(signer), signing_key=signer, out_dir=tmp_path
    )
    json_path, html_path = export.written
    assert (json_path.name, html_path.name) == (JSON_NAME, HTML_NAME)

    # The reviewer pins the key from the signer, as PEM, hex or a key object.
    pem = signer.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    for trusted in (
        pem,
        _pub_hex(signer),
        signer.public_key(),
        [_key().public_key(), pem],
    ):
        result = check_reviewer_export(json_path.read_bytes(), trusted)
        assert (result.ok, result.reason) == (True, "signed")
        assert result.key_id == export.key_id
    assert verify_reviewer_export(html_path.read_bytes(), pem)


def test_summary_says_what_was_checked():
    signer = _key()
    receipt = _receipt(signer, checked_how="reopened")
    summary = export_reviewer_summary(receipt, signing_key=signer).summary
    assert summary["result"]["outcome"] == "confirmed"
    assert summary["check"] == {
        "checked_how": "reopened",
        "reopened": True,
        "pinned_fields": 1,
    }
    assert summary["source"]["sha256"] == receipt.sha256
    assert summary["source"]["signature"] == receipt.signature
    assert summary["source"]["key_id"] == receipt.key_id
    assert summary["signer"]["key_fingerprint"] == receipt.key_fingerprint
    assert "source_signer_trust" in summary["unknowns"]

    plain = export_reviewer_summary(
        _receipt(signer, checked_how="caller_check"), signing_key=signer
    )
    assert plain.summary["check"]["reopened"] is False
    assert {"check_contents", "not_reopened"} <= set(plain.summary["unknowns"])


def test_footer_sits_outside_the_signed_summary():
    signer = _key()
    export = export_reviewer_summary(_receipt(signer), signing_key=signer)
    envelope = json.loads(export.json_bytes)
    assert envelope["footer"] == FOOTER == "Verify this receipt offline"
    assert FOOTER not in json.dumps(envelope["summary"])
    assert FOOTER in export.html


def test_python_m_verify(tmp_path, capsys):
    signer = _key()
    export_reviewer_summary(_receipt(signer), signing_key=signer, out_dir=tmp_path)
    key_file = tmp_path / "signer.pub"
    key_file.write_bytes(
        signer.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    path = str(tmp_path / JSON_NAME)
    assert reviewer_export.main(["verify", path, "--key", str(key_file)]) == 0
    assert "Verified" in capsys.readouterr().out
    assert reviewer_export.main(["verify", path, "--key", _pub_hex(_key())]) == 1


# -- changed bytes and untrusted keys fail -------------------------------------


def test_every_single_byte_change_fails():
    signer = _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes
    trusted = signer.public_key()
    assert verify_reviewer_export(data, trusted)
    for i in range(len(data)):
        changed = bytearray(data)
        changed[i] = changed[i] ^ 0x01
        assert not verify_reviewer_export(bytes(changed), trusted), i


def test_page_edit_outside_the_signed_bytes_fails():
    signer = _key()
    page = export_reviewer_summary(_receipt(signer), signing_key=signer).html
    assert verify_reviewer_export(page.encode(), signer.public_key())
    edited = page.replace("<td>confirmed</td>", "<td>refuted</td>")
    assert edited != page
    result = check_reviewer_export(edited.encode(), signer.public_key())
    assert (result.ok, result.reason) == (False, "not_canonical")


def _resigned(data: bytes, mutate, signer) -> bytes:
    """Change the summary and recompute the digest, as a forger would."""
    envelope = json.loads(data)
    mutate(envelope["summary"])
    canonical = reviewer_export._canonical(envelope["summary"])
    envelope["sha256"] = reviewer_export.hashlib.sha256(canonical).hexdigest()
    if signer is not None:
        envelope["signature"] = base64.b64encode(
            signer.sign(reviewer_export.SIGNING_DOMAIN + canonical)
        ).decode()
    return reviewer_export._file_bytes(envelope)


def test_changed_outcome_with_recomputed_digest_fails():
    signer = _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes

    def refute(summary):
        summary["result"]["outcome"] = "refuted"

    result = check_reviewer_export(_resigned(data, refute, None), signer.public_key())
    assert (result.ok, result.reason) == (False, "bad_signature")


def test_changed_source_digest_fails():
    signer = _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes

    def swap(summary):
        summary["source"]["sha256"] = "f" * 64

    assert not verify_reviewer_export(_resigned(data, swap, None), signer.public_key())


def test_digest_mismatch_fails():
    signer = _key()
    envelope = json.loads(
        export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes
    )
    envelope["sha256"] = "0" * 64
    result = check_reviewer_export(
        reviewer_export._file_bytes(envelope), signer.public_key()
    )
    assert (result.ok, result.reason) == (False, "bad_digest")


def test_unknown_signer_fails():
    signer, stranger = _key(), _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes
    result = check_reviewer_export(data, stranger.public_key())
    assert (result.ok, result.reason) == (False, "unknown_signer")
    assert check_reviewer_export(data, []).reason == "unknown_signer"
    assert check_reviewer_export(data, None).reason == "unknown_signer"


def test_key_named_in_the_file_is_never_trusted(tmp_path):
    """A forger signs with their own key and names it inside the file."""
    from openadapt_flow.seal_keys import SoftwareSigner
    from openadapt_types.receipt import REGISTRY_SCHEMA

    signer, forger = _key(), _key()
    receipt = _receipt(signer)
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(receipt, signing_key=forger)
    # Pin the genuine source independently of the key signing the copy.
    entry = SoftwareSigner(signer, "generated").registry_entry()
    keys = tmp_path / "registry.json"
    keys.write_text(
        json.dumps(
            {"schema": REGISTRY_SCHEMA, "keys": [dict(entry, role="this_computer")]}
        )
    )
    data = export_reviewer_summary(receipt, keys=keys, signing_key=forger).json_bytes
    embedded = json.loads(data)["summary"]["signer"]["public_key"]
    assert embedded == _pub_hex(forger)
    assert check_reviewer_export(data, signer.public_key()).reason == "unknown_signer"


def test_revoked_key_fails():
    signer = _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes
    entry = {"public_key": _pub_hex(signer), "status": "revoked"}
    assert check_reviewer_export(data, [entry]).reason == "revoked_key"
    # Listed twice, once revoked, stays revoked.
    assert (
        check_reviewer_export(data, [_pub_hex(signer), entry]).reason == "revoked_key"
    )


def test_unsigned_summary_is_labelled_and_refused():
    export = export_reviewer_summary(_receipt(None))
    assert not export.signed
    assert export.summary["integrity"] == "unsigned_summary"
    assert "Unsigned summary" in export.html
    assert "source_unsigned" in export.summary["unknowns"]
    assert (
        check_reviewer_export(export.json_bytes, _key().public_key()).reason
        == "unsigned"
    )


@pytest.mark.parametrize("change", ["unsigned", "payload", "signature"])
def test_unsigned_or_changed_wrap_cannot_get_a_signed_copy(tmp_path, change):
    signer = _key()
    data = _receipt(None if change == "unsigned" else signer).to_dict()
    if change == "payload":
        data["outcome"] = "refuted"
    elif change == "signature":
        data["signature"] = base64.b64encode(bytes(64)).decode()
    out = tmp_path / "copy"
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(data, signing_key=signer, out_dir=out)
    assert not out.exists()


def test_duplicate_keys_and_extra_fields_are_malformed():
    signer = _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=signer).json_bytes
    doubled = data.replace(b'"footer":', b'"footer": "x",\n  "footer":', 1)
    assert check_reviewer_export(doubled, signer.public_key()).reason == "malformed"

    def add(summary):
        summary["result"]["patient_id"] = PATIENT

    smuggled = _resigned(data, add, signer)
    assert check_reviewer_export(smuggled, signer.public_key()).reason == "malformed"


# -- no identifiers, no uploads -----------------------------------------------


def _hostile_receipt(key):
    return _receipt(
        key,
        action=f"save_note_for_{PATIENT_NAME.replace(' ', '_')}",
        request_key=f"{getpass.getuser()}@{platform.node()}:{ALICE_PATH}",
        identity={
            "patient_id": PATIENT,
            "name": PATIENT_NAME,
            "file": ALICE_PATH,
            "host": platform.node(),
            "ip": "10.0.0.17",
            "mac": "a4:83:e7:12:34:56",
            "token": "-----BEGIN " + "PRIVATE KEY-----",
        },
        declared_by={"patient_id": ALICE_PATH},
        reason=f"saved {PATIENT_NAME} from {ALICE_PATH} via http://10.0.0.17/emr",
    )


def test_identifiers_in_the_source_never_reach_the_copy(tmp_path):
    signer = _key()
    export = export_reviewer_summary(
        _hostile_receipt(signer), signing_key=signer, out_dir=tmp_path
    )
    planted = [
        PATIENT,
        PATIENT_NAME,
        "Jane_Doe",
        "/Users/alice",
        "alice",
        "10.0.0.17",
        "a4:83:e7",
        "BEGIN PRIVATE",
        "http://",
        "save_note_for",
        "rk-1",
        str(Path.home()),
        getpass.getuser(),
    ]
    node = platform.node().split(".")[0]
    if len(node) >= 3:
        planted.append(node)
    for path in export.written:
        text = path.read_text(encoding="utf-8")
        for value in planted:
            assert value not in text, (path.name, value)
    # Only the allow-listed fields, at every level.
    summary = export.summary
    assert set(summary) == reviewer_export._TOP_KEYS
    assert set(summary["source"]) == reviewer_export._SOURCE_KEYS
    assert set(summary["check"]) == {"checked_how", "reopened", "pinned_fields"}


@pytest.mark.parametrize(
    "category",
    ["/Users/alice/x", "notes@clinic.example", "a b", "Chart-Note", "x" * 60],
)
def test_a_category_that_could_identify_is_refused(category):
    with pytest.raises(ReviewerExportError):
        export_reviewer_summary(_receipt(None), task_category=category)


def test_this_computers_names_stop_the_export(monkeypatch):
    monkeypatch.setattr(reviewer_export, "_local_names", lambda: ["chart-note"])
    with pytest.raises(ReviewerExportError, match="user, host or home"):
        export_reviewer_summary(_receipt(None), task_category="chart-note")


@pytest.mark.parametrize(
    "text",
    [
        "/Users/alice/a",
        "/home/bob/x",
        "C:\\Users\\carol",
        "https://emr.example/p/1",
        "nurse@clinic.org",
        "192.168.1.20",
        "fe80::1ff:fe23:4567:890a",
        "a4:83:e7:12:34:56",
        "-----BEGIN PUBLIC KEY-----",
    ],
)
def test_scan_catches_identifier_shapes(text):
    body = {"schema": reviewer_export.REVIEWER_SCHEMA, "task_category": text}
    with pytest.raises(ReviewerExportError):
        reviewer_export._refuse_identifiers(body)


def test_module_has_no_network_code():
    source = Path(reviewer_export.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not imported & {
        "socket",
        "urllib",
        "http",
        "requests",
        "httpx",
        "ssl",
        "aiohttp",
    }


def test_page_makes_no_requests_and_runs_no_script():
    signer = _key()
    page = export_reviewer_summary(_hostile_receipt(signer), signing_key=signer).html
    lowered = page.lower()
    for marker in (
        "<script",
        "src=",
        "href=",
        "<link",
        "<img",
        "<iframe",
        "url(",
        "@import",
    ):
        assert marker not in lowered, marker
    assert "default-src 'none'" in page


# -- quickstart runs -----------------------------------------------------------


def _report_run(tmp_path: Path, *, sample=False) -> Path:
    from openadapt_flow.ir import RunReport
    from openadapt_flow.receipt import _build_tutorial_receipt, build_receipt

    run = tmp_path / "openadapt-quickstart" / "run-1"
    run.mkdir(parents=True)
    fixture = Path(__file__).parent / "fixtures" / "seal_view" / "run-1" / "report.json"
    report = json.loads(fixture.read_bytes())
    report["params"].update(patient=PATIENT_NAME, path=ALICE_PATH)
    if sample:
        report["synthetic_app"] = True
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")
    build = _build_tutorial_receipt if sample else build_receipt
    summary = build(RunReport.model_validate(report))
    (run / "run-summary.json").write_bytes(summary.canonical_json())
    return run


def _quickstart_run(tmp_path: Path) -> Path:
    from openadapt_flow.offline_seal import seal_run

    run = _report_run(tmp_path)
    seal_run(run, enqueue=False)
    return run


def _receipt_run(tmp_path: Path) -> Path:
    from openadapt_flow.receipt_record import write_receipt_record

    run = _report_run(tmp_path)
    write_receipt_record(run)
    return run


def _tamper(run: Path, change: str) -> None:
    def flip(text):
        return ("A" if text[0] != "A" else "B") + text[1:]

    if change == "report":
        path = run / "report.json"
        (run / "report.pre-seal.json").write_bytes(path.read_bytes())
        data = json.loads(path.read_bytes())
        data["params"]["extra"] = "changed"
    elif change == "summary":
        path = run / "run-summary.json"
        data = json.loads(path.read_bytes())
        data["steps_ok"] = data["steps_total"] = 42
        # A self-consistent unsigned digest cannot authorize different facts.
        del data["receipt_digest"]
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
        data["receipt_digest"] = hashlib.sha256(canonical).hexdigest()
    elif change.startswith("seal"):
        path = run / "seal.json"
        data = json.loads(path.read_bytes())
        if change == "seal_unsigned":
            del data["signature"]
        else:
            data["signature"] = flip(data["signature"])
    else:
        path = run / "receipt.json"
        data = json.loads(path.read_bytes())
        if change == "receipt_unsigned":
            data["signatures"] = []
        elif change == "receipt_signature":
            data["signatures"][0]["sig"] = flip(data["signatures"][0]["sig"])
        else:
            payload = json.loads(base64.b64decode(data["payload"]))
            payload["predicate"]["model_calls"] += 1
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            data["payload"] = base64.b64encode(raw).decode()
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    "make_run,change",
    [
        (_quickstart_run, "seal_signature"),
        (_quickstart_run, "seal_unsigned"),
        (_quickstart_run, "report"),
        (_quickstart_run, "summary"),
        (_receipt_run, "receipt_payload"),
        (_receipt_run, "receipt_signature"),
        (_receipt_run, "receipt_unsigned"),
        (_receipt_run, "report"),
        (_receipt_run, "summary"),
    ],
)
def test_invalid_run_is_refused_before_signing(tmp_path, make_run, change):
    from unittest.mock import Mock

    run = make_run(tmp_path)
    _tamper(run, change)
    signer = Mock()
    signer.public_raw.return_value = bytes.fromhex(_pub_hex(_key()))
    out = tmp_path / "review"
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(run, signing_key=signer, out_dir=out)
    signer.sign.assert_not_called()
    assert not out.exists()


@pytest.mark.parametrize("make_run", [_quickstart_run, _receipt_run])
def test_signature_must_use_canonical_base64(tmp_path, make_run):
    run = make_run(tmp_path)
    is_seal = make_run is _quickstart_run
    path = run / ("seal.json" if is_seal else "receipt.json")
    data = json.loads(path.read_bytes())
    entry, field = (data, "signature") if is_seal else (data["signatures"][0], "sig")
    signature = entry[field]
    # Only the two high bits of the last base64 digit carry signature data.
    entry[field] = signature[:-3] + chr(ord(signature[-3]) + 1) + "=="
    assert base64.b64decode(entry[field]) == base64.b64decode(signature)
    path.write_text(json.dumps(data))
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(run, signing_key=_key())


@pytest.mark.parametrize("make_run", [_quickstart_run, _receipt_run])
def test_missing_report_refuses_even_with_a_signed_pre_seal_report(tmp_path, make_run):
    run = make_run(tmp_path)
    (run / "report.json").rename(run / "report.pre-seal.json")
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(run, signing_key=_key())


def test_legacy_summary_needs_a_valid_seal(tmp_path):
    run = _quickstart_run(tmp_path)
    (run / "run-summary.json").rename(run / "receipt.json")
    signer = _key()
    copy = export_reviewer_summary(run, signing_key=signer)
    assert verify_reviewer_export(copy.json_bytes, signer.public_key())

    (run / "seal.json").unlink()
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(run, signing_key=signer)


def test_receipt_without_summary_or_evidence_scope(tmp_path):
    from openadapt_flow.receipt_record import write_receipt_record

    report = {"results": [], "execution_outcome": "VERIFIED"}
    (tmp_path / "report.json").write_text(json.dumps(report))
    write_receipt_record(tmp_path)
    signer = _key()
    copy = export_reviewer_summary(tmp_path, signing_key=signer)
    assert copy.summary["result"]["outcome"] == "VERIFIED"
    assert copy.summary["check"]["reopened"] is None
    assert verify_reviewer_export(copy.json_bytes, signer.public_key())


def test_quickstart_run_writes_a_reviewer_copy(tmp_path):
    run = _quickstart_run(tmp_path)
    signer = _key()
    export = write_reviewer_copy(run, signer=signer)
    assert [p.parent for p in export.written] == [run / REVIEWER_DIR] * 2
    card = read_card(run)
    summary = export.summary
    assert summary["source"]["sha256"] == card.report_sha256
    assert summary["source"]["key_id"] == card.key_id
    assert summary["result"] == {
        "outcome": "VERIFIED",
        "steps_ok": 6,
        "steps_total": 6,
        "model_calls": 0,
    }
    assert summary["check"]["effects_confirmed"] == 2
    assert summary["check"]["reopened"] is None
    assert "reopen_not_recorded" in summary["unknowns"]
    data = (run / REVIEWER_DIR / JSON_NAME).read_bytes()
    assert verify_reviewer_export(data, signer.public_key())
    assert not verify_reviewer_export(data, _key().public_key())
    for path in export.written:
        text = path.read_text(encoding="utf-8")
        assert PATIENT_NAME not in text and "/Users/alice" not in text
        assert str(tmp_path) not in text


def test_quickstart_reviewer_copy_signed_by_the_seal_signer(tmp_path, monkeypatch):
    """The default signer is the Seal key from ``openadapt_flow`` (a ``public_raw`` signer)."""

    from openadapt_flow.seal_keys import SoftwareSigner

    key = _key()
    offline_seal = pytest.importorskip("openadapt_flow.offline_seal")
    signer = SoftwareSigner(key, "generated")
    monkeypatch.setattr(offline_seal, "signer_for", lambda *args, **kwargs: signer)
    export = write_reviewer_copy(_quickstart_run(tmp_path))
    assert verify_reviewer_export(export.json_bytes, key.public_key())


def test_card_must_still_match_a_verified_run(tmp_path):
    run = _quickstart_run(tmp_path)
    card = read_card(run)
    signer = _key()
    copy = export_reviewer_summary(card, signing_key=signer)
    assert verify_reviewer_export(copy.json_bytes, signer.public_key())
    _tamper(run, "report")
    with pytest.raises(ReviewerExportError, match="Not verified"):
        export_reviewer_summary(card, signing_key=signer)


def test_no_seal_no_copy(tmp_path):
    with pytest.raises(ReviewerExportError):
        write_reviewer_copy(tmp_path, signer=_key())
    with pytest.raises(ReviewerExportError):
        export_reviewer_summary(tmp_path)


# -- the public API ------------------------------------------------------------


def test_exported_from_openadapt_and_wrap_receipt():
    assert openadapt.export_reviewer_summary is export_reviewer_summary
    assert openadapt.verify_reviewer_export is verify_reviewer_export
    assert "export_reviewer_summary" in openadapt.__all__
    signer = _key()
    export = _receipt(signer).export_reviewer_summary(signing_key=signer)
    assert verify_reviewer_export(export.json_bytes, signer.public_key())


def test_same_input_same_bytes():
    from datetime import datetime, timezone

    signer = _key()
    receipt = _receipt(signer)
    when = datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)
    one = export_reviewer_summary(receipt, signing_key=signer, now=when)
    two = export_reviewer_summary(receipt, signing_key=signer, now=when)
    assert one.json_bytes == two.json_bytes and one.html == two.html


# -- quickstart runs on the sample app: a signed receipt.json, no seal.json ----


def _sample_run(tmp_path, monkeypatch, key, level="reopened") -> Path:
    from openadapt_flow import offline_seal
    from openadapt_flow.receipt_record import build_statement
    from openadapt_flow.seal_keys import SoftwareSigner
    from openadapt_types import receipt as r
    from openadapt_types.check_level import VERIFIED_LEVELS, CheckLevel

    demo = SoftwareSigner(key, "generated", "demo")
    monkeypatch.setattr(
        offline_seal, "demo_signer_for", lambda home=None: demo, raising=False
    )
    run = _report_run(tmp_path, sample=True)
    raw = (run / "report.json").read_bytes()
    statement, _ = build_statement(json.loads(raw), hashlib.sha256(raw).hexdigest())
    predicate = statement["predicate"]
    scope = predicate["evidence_scope"]
    scope.update(
        check_level=level,
        not_covered=["outbound_effects", "server_side_async_effects"],
        read_back_at="2026-12-14T03:00:00Z",
    )
    if CheckLevel.from_label(level) in VERIFIED_LEVELS:
        scope["basis"] = (
            "reopened_record" if level == "reopened" else "post_save_screen"
        )
    else:
        # Types before 0.24.3 called this screen check SHOWN.
        scope.pop("basis", None)
        scope["word"] = "SHOWN"
        predicate["outcome"] = "UNKNOWN"
    envelope = r.sign_statement(statement, [(demo.key_id, demo.sign)])
    (run / "receipt.json").write_text(json.dumps(envelope), encoding="utf-8")
    return run


def test_sample_app_run_reports_the_reopen(tmp_path, monkeypatch):
    from openadapt_types.check_level import VERIFIED_LEVELS, CheckLevel

    signer = _key()
    run = _sample_run(tmp_path, monkeypatch, _key())
    export = write_reviewer_copy(run, signer=signer)
    summary = export.summary
    assert summary["source"]["kind"] == "quickstart_receipt"
    assert (
        summary["source"]["sha256"]
        == hashlib.sha256((run / "report.json").read_bytes()).hexdigest()
    )
    assert summary["source"]["provenance"] == "synthetic-tutorial"
    assert summary["result"]["word"] == (
        "VERIFIED" if CheckLevel.REOPENED in VERIFIED_LEVELS else "SHOWN"
    )
    assert summary["check"]["checked_how"] == "reopened"
    assert summary["check"]["reopened"] is True
    assert summary["check"]["not_covered"] == [
        "outbound_effects",
        "server_side_async_effects",
    ]
    assert "The bundled sample app" in export.html
    assert "outbound effects" in export.html
    assert verify_reviewer_export(export.json_bytes, signer.public_key())
    for path in export.written:
        text = path.read_text(encoding="utf-8")
        assert PATIENT_NAME not in text and "prog-7f5b" not in text


def test_sample_app_run_not_reopened_says_so(tmp_path, monkeypatch):
    run = _sample_run(tmp_path, monkeypatch, _key(), level="same_screen")
    summary = write_reviewer_copy(run, signer=_key()).summary
    assert summary["check"]["reopened"] is False
    assert "not_reopened" in summary["unknowns"]


def test_sample_app_run_is_signed_with_the_demo_key(tmp_path, monkeypatch):
    """A run on the sample app is never signed with this computer's Seal key."""
    offline_seal = pytest.importorskip("openadapt_flow.offline_seal")
    demo = _key()

    def seal_key(*args, **kwargs):
        raise AssertionError("the sample app's copy asked for the Seal key")

    monkeypatch.setattr(offline_seal, "signer_for", seal_key)
    export = write_reviewer_copy(_sample_run(tmp_path, monkeypatch, demo))
    assert verify_reviewer_export(export.json_bytes, demo.public_key())


def test_not_covered_items_are_shape_checked(tmp_path, monkeypatch):
    from openadapt_types import receipt as r

    key = _key()
    run = _sample_run(tmp_path, monkeypatch, key)
    path = run / "receipt.json"
    envelope = json.loads(path.read_bytes())
    statement = json.loads(base64.b64decode(envelope["payload"]))
    statement["predicate"]["evidence_scope"]["not_covered"] = ["see /Users/alice/x"]
    payload = r.canonical_json(statement).encode()
    envelope["payload"] = base64.b64encode(payload).decode()
    envelope["signatures"][0]["sig"] = base64.b64encode(
        key.sign(r.pae(r.PAYLOAD_TYPE, payload))
    ).decode()
    path.write_text(json.dumps(envelope))
    with pytest.raises(ReviewerExportError):
        write_reviewer_copy(run, signer=_key())


def test_hex_key_file_verifies(tmp_path):
    """A ``.pub`` file holding hex and a newline, as the Seal home writes it."""
    signer = _key()
    export_reviewer_summary(_receipt(signer), signing_key=signer, out_dir=tmp_path)
    key_file = tmp_path / "ed25519.pub"
    key_file.write_text(_pub_hex(signer) + "\n", encoding="ascii")
    data = (tmp_path / JSON_NAME).read_bytes()
    assert verify_reviewer_export(data, key_file.read_bytes())
    path = str(tmp_path / JSON_NAME)
    assert reviewer_export.main(["verify", path, "--key", str(key_file)]) == 0
