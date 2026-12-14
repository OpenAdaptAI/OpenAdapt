"""Reviewer copies: built from an allow-list, checked offline against keys you trust.

Every test runs with real sockets blocked, so a lookup or upload the export or
the check tried would fail the test instead of reaching a network.
"""

from __future__ import annotations

import ast
import base64
import getpass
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


def test_key_named_in_the_file_is_never_trusted():
    """A forger signs with their own key and names it inside the file."""
    signer, forger = _key(), _key()
    data = export_reviewer_summary(_receipt(signer), signing_key=forger).json_bytes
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


def _quickstart_run(tmp_path: Path) -> Path:
    from test_quickstart import RECEIPT, SEAL

    run = tmp_path / "openadapt-quickstart" / "run-1"
    run.mkdir(parents=True)
    (run / "run-summary.json").write_text(json.dumps(RECEIPT), encoding="utf-8")
    (run / "seal.json").write_text(json.dumps(SEAL), encoding="utf-8")
    (run / "report.json").write_text(
        json.dumps({"params": {"patient": PATIENT_NAME}, "path": ALICE_PATH}),
        encoding="utf-8",
    )
    return run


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

    class SealSigner:
        def __init__(self, key):
            self.key = key

        def sign(self, message: bytes) -> bytes:
            return self.key.sign(message)

        def public_raw(self) -> bytes:
            return bytes.fromhex(_pub_hex(self.key))

    key = _key()
    offline_seal = pytest.importorskip("openadapt_flow.offline_seal")
    monkeypatch.setattr(offline_seal, "signer_for", lambda _home: SealSigner(key))
    export = write_reviewer_copy(_quickstart_run(tmp_path))
    assert verify_reviewer_export(export.json_bytes, key.public_key())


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


def _statement(level: str = "reopened") -> dict:
    """The shape of a sample-app run's receipt statement, from a real quickstart run."""
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [
            {"name": "report.json", "digest": {"sha256": "5" * 64}},
            {"name": "report.canonical", "digest": {"sha256": "a" * 64}},
            {"name": "bundle", "digest": {"sha256": "8" * 64}},
        ],
        "predicateType": "https://openadapt.ai/record/run/v1",
        "predicate": {
            "checks": {
                "effects": {"confirmed": 1, "required": 1},
                "postconditions": {"confirmed": 9, "required": 9},
                "identity": {"confirmed": 5, "required": 5},
            },
            "evidence_scope": {
                "basis": "reopened_record",
                "check_level": level,
                "not_covered": ["outbound_effects", "server_side_async_effects"],
                "word": "VERIFIED",
            },
            "lines": [{"check": "confirmed", "operation": "irreversible_write"}],
            "model_calls": 0,
            "outcome": "VERIFIED",
            "program": {"id": "prog-7f5b6f0dccd7811e"},
            "started_hour": "2026-12-14T03:00:00Z",
            "steps": {"ok": 6, "total": 6},
        },
    }


def _sample_run(tmp_path: Path, key, statement=None) -> Path:
    run = tmp_path / "openadapt-quickstart" / "run-1"
    run.mkdir(parents=True)
    payload = json.dumps(statement or _statement()).encode()
    envelope = {
        "payloadType": "application/vnd.in-toto+json",
        "payload": base64.b64encode(payload).decode(),
        "signatures": [
            {
                "keyid": "seal-ed25519-35a8d62c86322161",
                "sig": base64.b64encode(key.sign(payload)).decode(),
            }
        ],
    }
    (run / "receipt.json").write_text(json.dumps(envelope), encoding="utf-8")
    summary = {
        "schema_version": "openadapt.run-receipt/v2",
        "outcome": "VERIFIED",
        "provenance": "synthetic-tutorial",
    }
    (run / "run-summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (run / "report.json").write_text(
        json.dumps({"params": {"patient": PATIENT_NAME}, "path": ALICE_PATH}),
        encoding="utf-8",
    )
    return run


def test_sample_app_run_reports_the_reopen(tmp_path):
    signer = _key()
    run = _sample_run(tmp_path, _key())
    export = write_reviewer_copy(run, signer=signer)
    summary = export.summary
    assert summary["source"]["kind"] == "quickstart_receipt"
    assert summary["source"]["sha256"] == "5" * 64  # report.json, not the bundle
    assert summary["source"]["provenance"] == "synthetic-tutorial"
    assert summary["result"]["word"] == "VERIFIED"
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


def test_sample_app_run_not_reopened_says_so(tmp_path):
    run = _sample_run(tmp_path, _key(), _statement(level="same_screen"))
    summary = write_reviewer_copy(run, signer=_key()).summary
    assert summary["check"]["reopened"] is False
    assert "not_reopened" in summary["unknowns"]


def test_sample_app_run_is_signed_with_the_demo_key(tmp_path, monkeypatch):
    """A run on the sample app is never signed with this computer's Seal key."""
    offline_seal = pytest.importorskip("openadapt_flow.offline_seal")
    demo = _key()

    class Signer:
        def __init__(self, key):
            self.key = key

        def sign(self, message):
            return self.key.sign(message)

        def public_raw(self):
            return bytes.fromhex(_pub_hex(self.key))

    def seal_key(_home):
        raise AssertionError("the sample app's copy asked for the Seal key")

    monkeypatch.setattr(offline_seal, "signer_for", seal_key)
    monkeypatch.setattr(
        offline_seal, "demo_signer_for", lambda _home: Signer(demo), raising=False
    )
    export = write_reviewer_copy(_sample_run(tmp_path, demo))
    assert verify_reviewer_export(export.json_bytes, demo.public_key())


def test_not_covered_items_are_shape_checked(tmp_path):
    statement = _statement()
    statement["predicate"]["evidence_scope"]["not_covered"] = ["see /Users/alice/x"]
    run = _sample_run(tmp_path, _key(), statement)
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
