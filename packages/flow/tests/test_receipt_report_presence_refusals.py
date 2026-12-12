"""Receipts, reports and Seals that refuse instead of standing for something.

A resume never reads a report it can't open or parse as "not synthetic"; an
authorized retry returns only a Seal its in-scope key signed and that
verifies; a receipt's every signature entry is checked, on any supported
openadapt-types, before any key decides; deep nesting is one sweep error;
``local-seal`` never prints a receipt's own text; and the resume command
refuses a manifest with a repeated key like ``resume()`` does.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("cryptography")

from openadapt_types import receipt as r  # noqa: E402

from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    ManifestUnreadable,
    seal_run,
    sign_subject,
    signer_for,
)
from openadapt_flow.receipt_record import write_receipt_record  # noqa: E402
from openadapt_flow.run_authorization import seal_authorized  # noqa: E402
from openadapt_flow.runtime.durable.checkpoint import (  # noqa: E402
    CHECKPOINTS_DIRNAME,
    MANIFEST_FILENAME,
    CheckpointStore,
    RunManifest,
)

from .test_handoff import REPORT  # noqa: E402
from .test_receipt_structure_refusals import (  # noqa: E402
    _authorized,
    _resume_up_to_lease,
    _with_statement,
)
from .test_run_authorization import _run  # noqa: E402
from .test_synthetic_provenance_edges import DUPLICATE  # noqa: E402
from .test_synthetic_provenance_refusals import _run as _plain_run  # noqa: E402


@pytest.fixture()
def seal_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    seal_home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(seal_home))
    for name in ("OPENADAPT_SEAL_KEY", "OPENADAPT_SEAL_KEY_FILE", "OPENADAPT_RECEIPT"):
        monkeypatch.delenv(name, raising=False)
    return seal_home


def _no_key(*_a, **_k):
    raise AssertionError("a key was opened for a receipt that can't be sealed")


def _paused(tmp_path: Path) -> Path:
    """A paused run whose manifest says not synthetic."""
    run = tmp_path / "paused"
    run.mkdir()
    CheckpointStore(run).write_manifest(RunManifest(workflow_name="w", bundle_dir="b"))
    return run


# -- 1. a report on disk that can't be read is not "no report" -----------------


@pytest.mark.parametrize("how", ["orphaned_ciphertext", "dangling", "directory"])
def test_resume_refuses_a_report_name_it_cant_read(tmp_path, monkeypatch, how):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    if how == "orphaned_ciphertext":  # no set header names it
        (run / "report.json.enc").write_bytes(b"\x00ciphertext")
    elif how == "dangling":
        (run / "report.json").symlink_to(run / "gone.json")
    else:
        (run / "report.json").mkdir()
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


def test_resume_with_no_report_at_all_goes_on(tmp_path, monkeypatch):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    assert resume_mod.resume(run, SimpleNamespace(synthetic_app=False)) == "done"
    assert leased == ["lease"]


# -- 2. a readable report that doesn't parse is unknown provenance -------------

MALFORMED = {
    "json": b'{"synthetic_app": true',
    "bom": b"\xef\xbb\xbf" + json.dumps({**REPORT, "synthetic_app": True}).encode(),
    "duplicate": b'{"synthetic_app": true, "synthetic_app": false}',
    "not_object": b'[{"synthetic_app": true}]',
}


@pytest.mark.parametrize("how", sorted(MALFORMED))
def test_resume_refuses_a_report_that_doesnt_parse(tmp_path, monkeypatch, how):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    (run / "report.json").write_bytes(MALFORMED[how])
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


# -- 3. an authorized retry returns only a Seal that verifies under its key ----


@pytest.mark.parametrize("how", ["damaged_signature", "out_of_scope_signer"])
def test_an_authorized_retry_refuses_a_stored_seal_it_cant_vouch_for(tmp_path, how):
    home, signer = _authorized(tmp_path)
    run = _run(tmp_path, "r3")
    first = seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    wire = json.loads((run / SEAL_FILE).read_text())
    if how == "damaged_signature":
        wire["signature"] = base64.b64encode(bytes(64)).decode()
        code = "existing_seal_unreadable"
    else:
        other = sign_subject(
            "run-report",
            first.subject_sha256,
            first.run_id,
            signer=signer_for(tmp_path / "other-home"),
            authorization_sha256=first.authorization_sha256,
            scope_item=first.scope_item,
        )
        wire = other.wire()
        code = "already_sealed"
    (run / SEAL_FILE).write_text(json.dumps(wire))
    stored = (run / SEAL_FILE).read_bytes()
    with pytest.raises(LocalSealError) as exc:
        seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    assert exc.value.code == code
    assert (run / SEAL_FILE).read_bytes() == stored


def test_an_authorized_retry_still_returns_its_own_seal(tmp_path):
    home, signer = _authorized(tmp_path)
    run = _run(tmp_path, "r3")
    first = seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    assert seal_authorized(run, tmp_path / "auth", "r3", signer, home=home) == first


# -- 4. openadapt-types 0.24.2/0.24.3 carry no receipt_structure ---------------


@pytest.fixture(params=["native", "fallback"])
def types_release(request, monkeypatch):
    if request.param == "fallback":
        monkeypatch.delattr(r, "receipt_structure")
    return request.param


def test_seal_run_validates_and_seals_without_receipt_structure(
    seal_home, tmp_path, types_release
):
    run = _plain_run(tmp_path, "mine")
    write_receipt_record(run, signer=signer_for(seal_home))
    assert seal_run(run, home=seal_home).subject_kind == "run-report"
    bad = _plain_run(tmp_path, "bad")
    receipt = write_receipt_record(bad, signer=signer_for(seal_home))
    receipt["signatures"] = [{"keyid": "k"}]
    (bad / "receipt.json").write_text(json.dumps(receipt))
    with pytest.raises(LocalSealError) as exc:
        seal_run(bad, signer_factory=_no_key)
    assert exc.value.code == "receipt_unreadable"


# -- 5-6. every signature entry is checked, before the count decides -----------


def _sig(envelope: dict, value: str, index: int = 0) -> dict:
    signatures = [dict(s) for s in envelope["signatures"]]
    signatures[index]["sig"] = value
    return {**envelope, "signatures": signatures}


BAD_SIGS = {
    "not_base64": "!!not base64!!",
    "short": base64.b64encode(bytes(63)).decode(),
    "long": base64.b64encode(bytes(65)).decode(),
}


@pytest.mark.parametrize("how", sorted(BAD_SIGS))
def test_a_sig_that_isnt_64_bytes_of_base64_refuses_before_any_key(
    seal_home, tmp_path, types_release, how
):
    run = _plain_run(tmp_path, "run")
    receipt = write_receipt_record(run, signer=signer_for(tmp_path / "other"))
    (run / "receipt.json").write_text(json.dumps(_sig(receipt, BAD_SIGS[how])))
    with pytest.raises(LocalSealError) as exc:
        seal_run(run, signer_factory=_no_key)
    assert exc.value.code == "receipt_unreadable"


def test_verify_receipt_keeps_its_refusal_order_for_a_bad_sig(tmp_path):
    signer = signer_for(tmp_path / "k")
    run = _plain_run(tmp_path, "run")
    receipt = _sig(write_receipt_record(run, signer=signer), "!!not base64!!")
    assert r.receipt_structure(receipt).reason == "malformed"
    public = base64.b64encode(signer.public_raw()).decode()
    keys = [r.RoleKey(signer.key_id, public, "this_computer")]
    assert r.verify_receipt(receipt, keys).reason == "bad_signature"
    assert r.verify_receipt(receipt, []).reason == "unknown_signer"


def _cosigned(run: Path, tmp_path: Path) -> dict:
    first = signer_for(tmp_path / "first")
    second = signer_for(tmp_path / "second")
    receipt = write_receipt_record(run, signer=first)
    return r.add_signature(receipt, second.key_id, second.sign)


def test_a_damaged_cosigned_receipt_is_one_sweep_error(
    seal_home, tmp_path, types_release
):
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    damaged = _plain_run(runs, "a-damaged")
    cosigned = _plain_run(runs, "b-cosigned")
    real = _plain_run(runs, "c-real")
    receipt = _cosigned(damaged, tmp_path)
    (damaged / "receipt.json").write_text(json.dumps(_sig(receipt, "x", index=1)))
    (cosigned / "receipt.json").write_text(json.dumps(_cosigned(cosigned, tmp_path)))
    # A well-formed receipt another key co-signed is not this key's, not an error.
    assert seal_unsealed_runs(runs, seal_home) == (1, ["a-damaged: receipt_unreadable"])
    assert (real / SEAL_FILE).is_file()
    with pytest.raises(LocalSealError) as exc:
        seal_run(cosigned, signer_factory=_no_key)
    assert exc.value.code == "receipt_signed_elsewhere"


# -- 7. deep nesting is a refusal, never a RecursionError ----------------------

#: Deeper than the JSON parser goes; then within it, deeper than a recursive walk.
PARSE_DEEP, WALK_DEEP = 12000, 2000


def _deep(depth: int = PARSE_DEEP) -> str:
    return "[" * depth + "]" * depth


def _deep_statement() -> bytes:
    """A payload that parses as a statement but nests past any recursive walk."""
    head = {"_type": r.STATEMENT_TYPE, "predicateType": r.PREDICATE_TYPE}
    text = json.dumps({**head, "extra": "DEEP"}).replace('"DEEP"', _deep(WALK_DEEP))
    return text.encode()


@pytest.mark.parametrize(
    "where",
    ["receipt_file", "payload_parse", "payload_walk", "report_parse", "report_walk"],
)
def test_deep_nesting_is_one_sweep_error(seal_home, tmp_path, types_release, where):
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    deep = _plain_run(runs, "a-deep")
    real = _plain_run(runs, "b-real")
    code = "receipt_unreadable"
    if where.startswith("report"):
        depth = PARSE_DEEP if where == "report_parse" else WALK_DEEP
        (deep / "report.json").write_text('{"x": ' + _deep(depth) + "}")
        code = "report_unreadable"
    elif where == "receipt_file":
        (deep / "receipt.json").write_text(_deep())
    else:
        receipt = write_receipt_record(deep, signer=signer_for(tmp_path / "other"))
        raw = _deep().encode() if where == "payload_parse" else _deep_statement()
        payload = base64.b64encode(raw).decode()
        (deep / "receipt.json").write_text(json.dumps({**receipt, "payload": payload}))
    assert seal_unsealed_runs(runs, seal_home) == (1, [f"a-deep: {code}"])
    assert (real / SEAL_FILE).is_file()


def test_portable_receipt_structure_refuses_deep_nesting(tmp_path):
    run = _plain_run(tmp_path, "run")
    receipt = write_receipt_record(run, signer=signer_for(tmp_path / "k"))
    for raw in (_deep().encode(), _deep_statement()):
        deep = {**receipt, "payload": base64.b64encode(raw).decode()}
        assert r.receipt_structure(deep).reason == "malformed"


# -- 8. local-seal never prints a receipt's own text ---------------------------


def test_local_seal_never_prints_a_receipts_field_names(tmp_path, capsys):
    from openadapt_flow.__main__ import main

    sentinel = "SENTINEL_r12_7f3a"
    run = _plain_run(tmp_path, "run")
    receipt = write_receipt_record(run, signer=signer_for(tmp_path / "other"))
    bad = _with_statement(
        receipt, lambda s: s.update({sentinel: "https://example.invalid/"})
    )
    (run / "receipt.json").write_text(json.dumps(bad))
    assert main(["local-seal", "--home", str(tmp_path / "h"), "run", str(run)]) == 1
    err = capsys.readouterr().err
    assert "receipt_unreadable" in err
    assert sentinel not in err


# -- 9. the resume command refuses a manifest with a repeated key --------------


def test_resume_command_refuses_a_manifest_with_a_repeated_key(
    tmp_path, monkeypatch, capsys
):
    from openadapt_flow.__main__ import main

    run = tmp_path / "paused"
    (run / CHECKPOINTS_DIRNAME).mkdir(parents=True)
    (run / CHECKPOINTS_DIRNAME / MANIFEST_FILENAME).write_bytes(DUPLICATE)
    pause = SimpleNamespace(category="escalation", status="approved")
    monkeypatch.setattr(CheckpointStore, "read_pending", lambda _self: pause)
    assert main(["resume", str(run)]) == 3
    assert "Resume REFUSED" in capsys.readouterr().out


# -- 10. plaintext beside ciphertext, or a finished set missing its report -----


def test_resume_refuses_a_plaintext_report_beside_ciphertext(tmp_path, monkeypatch):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    (run / "report.json").write_bytes(json.dumps(REPORT).encode())
    (run / "report.json.enc").write_bytes(b"\x00ciphertext")
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


def test_a_finished_set_missing_its_recorded_report_refuses(tmp_path, monkeypatch):
    from openadapt_flow import at_rest
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import (
        _encrypted_env,
        _encrypted_run,
        _unfinished_encrypted_run,
    )

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _encrypted_run(tmp_path, "finished", synthetic=True)
        assert report_bytes_or_refuse(run) is not None
        (run / "report.json.enc").unlink()
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
        # A set never finished still has no report.
        unfinished = _unfinished_encrypted_run(tmp_path, "unfinished")
        for name in ("report.json", "report.json.enc"):
            (unfinished / name).unlink(missing_ok=True)
        assert report_bytes_or_refuse(unfinished) is None
    finally:
        at_rest._reset_for_tests()


# -- 11. NaN and Infinity are not JSON ------------------------------------------


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_resume_refuses_a_report_with_a_nonstandard_constant(
    tmp_path, monkeypatch, constant
):
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    (run / "report.json").write_bytes(
        b'{"synthetic_app": false, "score": ' + constant.encode() + b"}"
    )
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


# -- 12. the resume command calls resume() after its module was imported -------


def test_resume_command_survives_an_earlier_import_of_the_resume_module(
    tmp_path, monkeypatch, capsys, approver
):
    """Importing ``runtime.durable.resume`` first binds the package's
    ``resume`` name to that module; the command still calls the function."""
    import importlib

    from openadapt_flow.__main__ import main

    from .test_cli_new_commands import _approve, _install_fake_browser, _paused_run

    importlib.import_module("openadapt_flow.runtime.durable.resume")
    run = _paused_run(tmp_path)
    assert _approve(run, approver) == 0
    (run / "report.json").symlink_to(run / "gone.json")
    _install_fake_browser(monkeypatch, {})
    rc = main(["resume", str(run), "--require-approval", "--url", "http://app"])
    assert rc == 3
    assert "Resume REFUSED" in capsys.readouterr().out


# -- 13. plaintext beside ciphertext: neither signing path picks a key ---------


def _two_reports(tmp_path: Path, name: str, maker=_plain_run) -> Path:
    run = maker(tmp_path, name)
    (run / "report.json.enc").write_bytes(b"\x00ciphertext")
    return run


def test_a_receipt_refuses_a_plaintext_report_beside_ciphertext(seal_home, tmp_path):
    from openadapt_flow.receipt_record import receipt_after_run

    run = _two_reports(tmp_path, "run")
    note = receipt_after_run(run, {"OPENADAPT_RECEIPT": "on"})
    assert note == "receipt not written: manifest_unreadable"
    assert not (run / "receipt.json").exists()
    assert not seal_home.exists()  # no key opened or made


def test_seal_run_refuses_a_plaintext_report_beside_ciphertext(seal_home, tmp_path):
    run = _two_reports(tmp_path, "run")
    with pytest.raises(LocalSealError) as exc:
        seal_run(run, signer_factory=_no_key)
    assert exc.value.code == "manifest_unreadable"
    assert not (run / SEAL_FILE).exists()


def test_seal_authorized_refuses_a_plaintext_report_beside_ciphertext(tmp_path):
    home, _signer = _authorized(tmp_path)
    run = _two_reports(tmp_path, "r3", _run)
    with pytest.raises(LocalSealError) as exc:
        seal_authorized(run, tmp_path / "auth", "r3", home=home, signer_factory=_no_key)
    assert exc.value.code == "manifest_unreadable"
    assert not (run / SEAL_FILE).exists()


# -- 14. a finished set's authenticated index decides "no report" --------------


def test_an_indexed_report_gone_before_its_read_refuses(tmp_path, monkeypatch):
    """The index lists ``report.json``; its file goes between the index check
    and the read (a ``FileNotFoundError``): never "no report"."""
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _encrypted_run(tmp_path, "finished", synthetic=True)
        original = sealed_set.SealedSet.read_bytes

        def vanishing(self, rel):
            if rel == "report.json":
                (run / "report.json.enc").unlink(missing_ok=True)
            return original(self, rel)

        monkeypatch.setattr(sealed_set.SealedSet, "read_bytes", vanishing)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_an_explicit_key_opening_a_set_with_no_report_means_none(tmp_path, monkeypatch):
    """Sealed under ``key``, with the configured key another: a finished set
    whose authenticated index lists no report has none."""
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "no-report"
        with sealed_set.writing(run, "run", "the-run-key"):
            pass
        monkeypatch.setenv(crypto.ENV_KEY, "the-configured-key")
        with pytest.raises(ManifestUnreadable):  # the configured key can't tell
            report_bytes_or_refuse(run)
        assert report_bytes_or_refuse(run, "the-run-key") is None
        with pytest.raises(ManifestUnreadable):  # neither key opens it
            report_bytes_or_refuse(run, "a-wrong-key")
    finally:
        at_rest._reset_for_tests()


# -- 15. the package's resume export stays the function ------------------------


def test_durable_resume_is_callable_after_the_resume_command_imported_it():
    """``_cmd_resume`` imports ``runtime.durable.resume``; the package's
    ``resume`` name is still the function, in a fresh interpreter."""
    import subprocess
    import sys

    code = (
        "import argparse\n"
        "from openadapt_flow.__main__ import _cmd_resume\n"
        "_cmd_resume(argparse.Namespace(run_dir='/nonexistent-run'))\n"
        "from openadapt_flow.runtime.durable import resume\n"
        "import openadapt_flow.runtime.durable as durable\n"
        "assert callable(resume) and callable(durable.resume), resume\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize(
    "steps",
    [
        "import openadapt_flow.runtime.durable.resume as m\n",
        "import argparse\n"
        "from openadapt_flow.__main__ import _cmd_resume\n"
        "_cmd_resume(argparse.Namespace(run_dir='/nonexistent-run'))\n"
        "import openadapt_flow.runtime.durable.resume as m\n",
        "from openadapt_flow.runtime.durable import resume\n"
        "import openadapt_flow.runtime.durable.resume as m\n",
    ],
    ids=["module_first", "after_command", "after_export"],
)
def test_the_resume_module_keeps_its_names_in_any_import_order(steps):
    """``import ...durable.resume as m`` is the module, with ``resume_point``
    and ``was_compensated``; the package's ``resume`` still calls ``resume()``."""
    import subprocess
    import sys

    code = steps + (
        "assert callable(m.resume) and callable(m.resume_point)\n"
        "assert callable(m.was_compensated)\n"
        "from openadapt_flow.runtime.durable import resume\n"
        "import inspect\n"
        "assert 'replayer' in inspect.signature(resume).parameters\n"
        "m.resume = lambda *a, **k: ('called', a, k)\n"
        "assert resume(1, key=2) == ('called', (1,), {'key': 2}), resume(1, key=2)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
    )
    assert out.returncode == 0, out.stderr


# -- 16. a finished set's recorded report is never "none" ----------------------


def test_a_writer_reopened_on_a_finished_set_keeps_its_recorded_report(
    tmp_path, monkeypatch
):
    """A writer reopened on a finished set holds its authenticated file list:
    the report it lists, gone, is not "no report"."""
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _encrypted_run(tmp_path, "finished", synthetic=True)
        writer = sealed_set.SealedSetWriter(
            run, "run", crypto.resolve_key(None), resume=True
        )
        sealed_set.register_writer(writer)
        try:
            (run / "report.json.enc").unlink()
            with pytest.raises(ManifestUnreadable):
                report_bytes_or_refuse(run)
        finally:
            sealed_set.unregister_writer(writer)
    finally:
        at_rest._reset_for_tests()


@pytest.mark.parametrize("damage", ["stripped_index", "corrupted"])
def test_a_registered_writer_never_vouches_for_a_header_changed_on_disk(
    tmp_path, monkeypatch, damage
):
    """A header corrupted, or stripped of its index, after a writer reopened
    the set refuses through that writer just as a fresh open refuses it."""
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _encrypted_run(tmp_path, "finished", synthetic=True)
        writer = sealed_set.SealedSetWriter(
            run, "run", crypto.resolve_key(None), resume=True
        )
        sealed_set.register_writer(writer)
        try:
            assert report_bytes_or_refuse(run) is not None  # intact: reads
            header_path = run / sealed_set.HEADER
            if damage == "corrupted":
                header_path.write_text("{not json")
            else:
                header = json.loads(header_path.read_text())
                header.pop("index")
                header.pop("set_digest")
                header_path.write_text(json.dumps(header))
            with pytest.raises(ManifestUnreadable):
                report_bytes_or_refuse(run)
        finally:
            sealed_set.unregister_writer(writer)
    finally:
        at_rest._reset_for_tests()


def test_an_adopted_report_the_index_lists_gone_refuses(tmp_path, monkeypatch):
    """Another store's ciphertext adopted as ``report.json`` and listed in the
    authenticated index, then gone: open drops it, but it was recorded."""
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "adopted"
        key = crypto.resolve_key(None)
        writer = sealed_set.SealedSetWriter(run, "run", key)
        (run / "report.json").write_bytes(
            crypto.encrypt_bytes(b"{}", "another-store", aad=b"another-store")
        )
        writer.finalize(adopt_external=True)
        assert sealed_set.open_set(run).codec("report.json") == "external"
        (run / "report.json").unlink()
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_a_finished_header_with_no_index_refuses(tmp_path, monkeypatch):
    """A header with a finalization digest but ``index: null`` is a damaged
    finished set, not one never finished."""
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _encrypted_run(tmp_path, "finished", synthetic=True)
        header_path = run / sealed_set.HEADER
        header = json.loads(header_path.read_text())
        assert header["set_digest"]
        header["index"] = None
        header_path.write_text(json.dumps(header))
        (run / "report.json.enc").unlink()
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_a_receipt_refuses_a_report_directory_beside_ciphertext(seal_home, tmp_path):
    from openadapt_flow.receipt_record import receipt_after_run

    run = _plain_run(tmp_path, "run")
    (run / "report.json").unlink()
    (run / "report.json").mkdir()
    (run / "report.json.enc").write_bytes(b"\x00ciphertext")
    note = receipt_after_run(run, {"OPENADAPT_RECEIPT": "on"})
    assert note == "receipt not written: manifest_unreadable"
    assert not (run / "receipt.json").exists()
    assert not seal_home.exists()  # no key opened or made


# -- 17. a recorded report stays recorded --------------------------------------


def _adopted_report_gone(tmp_path: Path) -> Path:
    """A finished run whose authenticated index lists ``report.json`` as
    another store's ciphertext, then the file is gone."""
    from openadapt_flow import crypto, sealed_set

    run = tmp_path / "adopted"
    writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
    (run / "report.json").write_bytes(
        crypto.encrypt_bytes(b"{}", "another-store", aad=b"another-store")
    )
    writer.finalize(adopt_external=True)
    assert sealed_set.open_set(run).codec("report.json") == "external"
    (run / "report.json").unlink()
    return run


def test_an_unrelated_write_never_drops_a_recorded_report(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _adopted_report_gone(tmp_path)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
        sealed_set.write_bytes(run / "notes.txt", b"unrelated")
        assert sealed_set.read_bytes(run / "notes.txt") == b"unrelated"
        assert sealed_set.open_set(run).recorded("report.json")
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
        sealed_set.write_bytes(run / "notes.txt", b"again")  # and stays listed
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_a_parent_writer_never_masks_a_nested_runs_index(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        parent = tmp_path / "parent"
        run = _encrypted_run(parent, "nested", synthetic=True)
        (run / "report.json.enc").unlink()
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
        writer = sealed_set.SealedSetWriter(parent, "run", crypto.resolve_key(None))
        sealed_set.register_writer(writer)
        try:
            assert sealed_set.sealed_root(run / "report.json") == run
            with pytest.raises(ManifestUnreadable):
                report_bytes_or_refuse(run)
        finally:
            sealed_set.unregister_writer(writer)
    finally:
        at_rest._reset_for_tests()


def test_an_unfinished_header_that_fails_its_mac_refuses(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _unfinished_encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _unfinished_encrypted_run(tmp_path, "unfinished")
        for name in ("report.json", "report.json.enc"):
            (run / name).unlink(missing_ok=True)
        assert report_bytes_or_refuse(run) is None
        header_path = run / sealed_set.HEADER
        header = json.loads(header_path.read_text())
        assert header["version"] == sealed_set.ENVELOPE_VERSION
        assert "index" not in header and "set_digest" not in header
        header["mac"] = "0" * 64
        header_path.write_text(json.dumps(header))
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_a_receipt_refuses_a_recorded_report_thats_gone(
    seal_home, tmp_path, monkeypatch
):
    from openadapt_flow import at_rest
    from openadapt_flow.receipt_record import receipt_after_run

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _adopted_report_gone(tmp_path)
        note = receipt_after_run(run, {"OPENADAPT_RECEIPT": "on"})
        assert note == "receipt not written: manifest_unreadable"
        assert not (run / "receipt.json").exists()
        assert not seal_home.exists()  # no key opened or made
    finally:
        at_rest._reset_for_tests()


# -- 18. membership, codecs and headers are checked once, as recorded ----------


def _adopted_report(tmp_path: Path) -> Path:
    from openadapt_flow import crypto, sealed_set

    run = tmp_path / "adopted"
    writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
    (run / "report.json").write_bytes(
        crypto.encrypt_bytes(b"{}", "another-store", aad=b"another-store")
    )
    writer.finalize(adopt_external=True)
    return run


def test_refinalizing_never_erases_a_report_gone_after_reopen(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _adopted_report(tmp_path)
        writer = sealed_set.SealedSetWriter(
            run, "run", crypto.resolve_key(None), resume=True
        )
        (run / "report.json").unlink()
        writer.finalize(adopt_external=True)
        assert sealed_set.open_set(run).recorded("report.json")
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_plaintext_reappearing_at_an_external_path_refuses(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _adopted_report_gone(tmp_path)
        (run / "report.json").write_bytes(b'{"synthetic_app": true}')
        with pytest.raises(sealed_set.SealedSetError, match="plaintext"):
            sealed_set.open_set(run)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_an_unfinished_check_classifies_the_header_it_authenticated(
    tmp_path, monkeypatch
):
    """A finalization landing between two header reads: the snapshot that
    authenticates is the one classified."""
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _unfinished_encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _unfinished_encrypted_run(tmp_path, "unfinished")
        for name in ("report.json", "report.json.enc"):
            (run / name).unlink(missing_ok=True)
        real = sealed_set.authenticate_header

        def finalized_meanwhile(root):  # set_digest is outside the header MAC
            return {**real(root), "set_digest": "0" * 64}

        monkeypatch.setattr(sealed_set, "authenticate_header", finalized_meanwhile)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


@pytest.mark.parametrize("version", [1, 2])
def test_a_v3_header_relabelled_legacy_refuses(tmp_path, monkeypatch, version):
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _unfinished_encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _unfinished_encrypted_run(tmp_path, "unfinished")
        for name in ("report.json", "report.json.enc"):
            (run / name).unlink(missing_ok=True)
        header_path = run / sealed_set.HEADER
        header = json.loads(header_path.read_text())
        header["version"] = version
        header["mac"] = "0" * 64
        header_path.write_text(json.dumps(header))
        with pytest.raises(sealed_set.SealedSetError):
            sealed_set.read_header(run)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


@pytest.mark.parametrize("field", ["mac", "bucket_mac"])
def test_a_non_ascii_header_mac_refuses(tmp_path, monkeypatch, field):
    from openadapt_flow import at_rest, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env, _unfinished_encrypted_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _unfinished_encrypted_run(tmp_path, "unfinished")
        for name in ("report.json", "report.json.enc"):
            (run / name).unlink(missing_ok=True)
        header_path = run / sealed_set.HEADER
        header = json.loads(header_path.read_text())
        header[field] = "é" * 64
        header_path.write_text(json.dumps(header))
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


# -- 19. ciphertext, legacy headers and adoption are read as they are ----------


def _envelope() -> bytes:
    from openadapt_flow import crypto

    return crypto.encrypt_bytes(
        json.dumps({**REPORT, "synthetic_app": True}).encode(),
        "another-store",
        aad=b"another-store",
    )


def test_resume_refuses_a_report_that_is_still_an_encrypted_envelope(
    tmp_path, monkeypatch
):
    """The envelope's JSON object is not a report: it never says synthetic."""
    resume_mod, leased = _resume_up_to_lease(monkeypatch)
    run = _paused(tmp_path)
    (run / "report.json").write_bytes(_envelope())
    replayer = SimpleNamespace(synthetic_app=False)
    with pytest.raises(ManifestUnreadable):
        resume_mod.resume(run, replayer)
    assert leased == [] and replayer.synthetic_app is False


def test_an_adopted_external_report_is_never_returned_as_report_json(
    seal_home, tmp_path, monkeypatch
):
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import receipt_after_run, report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "adopted"
        writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
        (run / "report.json").write_bytes(_envelope())
        writer.finalize(adopt_external=True)
        assert sealed_set.open_set(run).codec("report.json") == "external"
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
        note = receipt_after_run(run, {"OPENADAPT_RECEIPT": "on"})
        assert note.startswith("receipt not written")
        assert not (run / "receipt.json").exists()
    finally:
        at_rest._reset_for_tests()


def test_a_second_finalize_keeps_a_report_the_first_published(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto, sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "twice"
        writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
        (run / "report.json").write_bytes(_envelope())
        writer.finalize(adopt_external=True)
        assert sealed_set.open_set(run).recorded("report.json")
        (run / "report.json").unlink()
        writer.finalize(adopt_external=True)
        assert sealed_set.open_set(run).recorded("report.json")
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()


def test_adoption_hashes_the_bytes_it_classified(tmp_path, monkeypatch):
    """Ciphertext replaced by plaintext between two reads is never sealed as
    another store's ciphertext."""
    from openadapt_flow import at_rest, crypto, sealed_set

    from .test_synthetic_receipts import _encrypted_env

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = tmp_path / "swapped"
        writer = sealed_set.SealedSetWriter(run, "run", crypto.resolve_key(None))
        target = run / "report.json"
        target.write_bytes(_envelope())
        real = sealed_set._read_entry  # the set's one physical reader

        def swap_after_first_read(path):
            data = real(path)
            if Path(path) == target:
                target.write_bytes(b'{"synthetic_app": false}')
            return data

        monkeypatch.setattr(sealed_set, "_read_entry", swap_after_first_read)
        with pytest.raises(sealed_set.SealedSetError):
            writer.finalize(adopt_external=True)
        monkeypatch.undo()
        if sealed_set.read_header(run).get("index") is not None:
            assert not sealed_set.open_set(run).recorded("report.json")
    finally:
        at_rest._reset_for_tests()


def _legacy_header(run: Path, version: int, /, **changes) -> None:
    from openadapt_flow import sealed_set

    run.mkdir(parents=True, exist_ok=True)
    header: dict = {"format": sealed_set.FORMAT, "version": version, "kind": "run"}
    if version == 1:
        header.update(salt="A" * 22 + "==", kdf="scrypt", kdf_n=32768, kdf_r=8)
        header.update(kdf_p=1)
    else:
        header.update(wrapped_key="AAAA", key_id="k2", data_key_id="0" * 32)
        header.update(index="AAAA", set_digest="d" * 64)
    header.update(changes)
    (run / sealed_set.HEADER).write_text(json.dumps(header))


@pytest.mark.parametrize(
    "version,field,value",
    [
        (1, "salt", None),
        (1, "salt", ""),
        (1, "kdf", None),
        (1, "kdf_n", None),
        (1, "kdf_n", "32768"),
        (1, "kdf_r", 0),
        (1, "kdf_p", True),
        (2, "wrapped_key", None),
        (2, "key_id", ""),
        (2, "data_key_id", 7),
        (1, "kdf", "pbkdf2"),
        (1, "salt", "not base64!"),
        (1, "salt", base64.b64encode(b"s" * 8).decode()),
        (1, "salt", base64.b64encode(b"s" * 17).decode()),
        (2, "data_key_id", "Z" * 32),
        (2, "data_key_id", "0" * 31),
        (2, "wrapped_key", "not base64!"),
        (2, "index", None),
        (2, "index", {"files": {}}),
        (2, "set_digest", None),
        (2, "set_digest", ""),
        (1, "kind", ["run"]),
        (1, "version", True),
        (2, "version", [2]),
    ],
)
def test_a_legacy_header_with_invalid_values_refuses(tmp_path, version, field, value):
    from openadapt_flow import sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    run = tmp_path / "legacy"
    _legacy_header(run, 1)
    assert report_bytes_or_refuse(run) is None  # a valid unfinished v1: none
    _legacy_header(run, version, **{field: value})
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.read_header(run)
    with pytest.raises(ManifestUnreadable):
        report_bytes_or_refuse(run)


@pytest.mark.parametrize("missing", ["index", "set_digest"])
def test_an_incomplete_v2_header_refuses_in_read_header(tmp_path, missing):
    """Only rotating a finished set writes version 2: no index or set digest
    is damage, for every reader of the header alike."""
    from openadapt_flow import sealed_set
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    run = tmp_path / "v2"
    _legacy_header(run, 2)
    assert sealed_set.read_header(run)["version"] == 2  # complete: reads
    header = json.loads((run / sealed_set.HEADER).read_text())
    del header[missing]
    (run / sealed_set.HEADER).write_text(json.dumps(header))
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.read_header(run)
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.open_set(run, "any-key")
    with pytest.raises(ManifestUnreadable):
        report_bytes_or_refuse(run)


def test_key_coverage_isolates_a_missing_or_damaged_header(tmp_path):
    """One root whose header is gone or malformed is that root uncovered;
    the roots after it are still inventoried."""
    from openadapt_flow import sealed_set
    from openadapt_flow.key_rotation import key_coverage

    gone = tmp_path / "gone"
    gone.mkdir()
    listed_kind = tmp_path / "listed-kind"
    _legacy_header(listed_kind, 1, kind=["run"])
    legacy = tmp_path / "legacy"
    _legacy_header(legacy, 1)
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.read_header(listed_kind)
    out = key_coverage([gone, listed_kind, legacy], keys={"k2": "a-key"})
    reasons = [entry["reason"] for entry in out["sets"]]
    assert reasons == [
        "authentication_failed",
        "authentication_failed",
        "legacy_unlabelled",
    ]
    assert out["sets"][0]["header_sha256"] is None
    assert out["complete"] is False


def test_deep_nesting_at_an_external_path_refuses(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto
    from openadapt_flow.receipt_record import report_bytes_or_refuse

    from .test_synthetic_receipts import _encrypted_env

    deep = b"[" * 200_000
    assert crypto.is_encrypted(deep) is False
    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _adopted_report_gone(tmp_path)
        (run / "report.json").write_bytes(deep)
        with pytest.raises(ManifestUnreadable):
            report_bytes_or_refuse(run)
    finally:
        at_rest._reset_for_tests()
