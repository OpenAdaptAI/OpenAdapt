"""``seal_authorized`` checks everything before it opens a key, and seals
exactly the report it checked, in an encrypted run folder too."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("cryptography")

from openadapt_flow.offline_seal import (  # noqa: E402
    SEAL_FILE,
    LocalSealError,
    signer_for,
)
from openadapt_flow.run_authorization import seal_authorized  # noqa: E402

from .test_run_authorization import Person, _clean_env, _run, _setup  # noqa: E402,F401


def _signed(tmp_path):
    person = Person()
    home, signer, statement, _ = _setup(tmp_path, person)
    person.sign(statement)
    return home, signer


@pytest.mark.parametrize(
    ("item", "run_kwargs", "reason"),
    [
        ("r9", {}, "auth_scope_mismatch"),
        ("r3", {"profile": "demo"}, "auth_scope_mismatch"),
        ("r3", {"bundle": "d" * 64}, "auth_bundle_mismatch"),
        ("r3", {"bom": True}, "report_unreadable"),
    ],
)
def test_a_refused_run_never_opens_or_makes_a_key(tmp_path, item, run_kwargs, reason):
    _signed(tmp_path)
    bom = run_kwargs.pop("bom", False)
    run = _run(tmp_path, "run", **run_kwargs)
    if bom:  # a synthetic report one parser would read and another not
        report = {
            **json.loads((run / "report.json").read_text()),
            "synthetic_app": True,
        }
        (run / "report.json").write_bytes(b"\xef\xbb\xbf" + json.dumps(report).encode())
    fresh = tmp_path / "fresh-home"
    with pytest.raises(LocalSealError) as exc:
        seal_authorized(
            run,
            tmp_path / "auth",
            item,
            home=fresh,
            signer_factory=lambda: signer_for(fresh),
        )
    assert exc.value.code == reason
    assert not fresh.exists()
    assert not (run / SEAL_FILE).exists()


def test_a_report_swapped_after_the_check_is_never_sealed(tmp_path, monkeypatch):
    from openadapt_flow import offline_seal

    home, signer = _signed(tmp_path)
    run = _run(tmp_path, "r3")
    original = offline_seal.seal_run

    def swap_then_seal(*args, **kwargs):
        report = json.loads((run / "report.json").read_text())
        report["execution_outcome"] = "FAILED"
        (run / "report.json").write_text(json.dumps(report))
        return original(*args, **kwargs)

    monkeypatch.setattr(offline_seal, "seal_run", swap_then_seal)
    with pytest.raises(LocalSealError) as exc:
        seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
    assert exc.value.code == "report_changed"
    assert not (run / SEAL_FILE).exists()


def test_an_encrypted_run_is_sealed_under_its_authorization(tmp_path, monkeypatch):
    from openadapt_flow import at_rest, crypto, sealed_set

    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.MODE_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "at-rest-home"))
    monkeypatch.setenv(crypto.ENV_KEY, "the-deployment-key")
    at_rest._reset_for_tests()
    try:
        home, signer = _signed(tmp_path)
        plain = _run(tmp_path, "plain")
        run = tmp_path / "runs" / "r3"
        with sealed_set.writing(run, "run", crypto.resolve_key(None)):
            sealed_set.write_bytes(
                run / "report.json", (plain / "report.json").read_bytes()
            )
        assert not (run / "report.json").exists()
        seal = seal_authorized(run, tmp_path / "auth", "r3", signer, home=home)
        assert seal.scope_item == "r3" and (run / SEAL_FILE).is_file()
    finally:
        at_rest._reset_for_tests()


def _envelope(subject_sha256: str, signatures: list) -> str:
    import base64

    from openadapt_types import receipt as r

    statement = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": "report.json", "digest": {"sha256": subject_sha256}}],
    }
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return json.dumps(
        {"payloadType": r.PAYLOAD_TYPE, "payload": payload, "signatures": signatures}
    )


def _bad_receipt(run, how: str) -> str:
    import hashlib

    path = run / "receipt.json"
    digest = hashlib.sha256((run / "report.json").read_bytes()).hexdigest()
    if how == "json":
        path.write_text("{not json")
    elif how == "dangling":
        path.symlink_to(run / "nowhere.json")
    elif how == "not_envelope":
        path.write_text('{"payload": 1}')
    elif how == "unsigned":
        path.write_text(_envelope(digest, []))
    else:
        assert how == "mismatch"  # a well-formed receipt over other report bytes
        from openadapt_flow.receipt_record import write_receipt_record

        report = {**json.loads((run / "report.json").read_text()), "results": []}
        (run / "report.json").write_text(json.dumps(report))
        write_receipt_record(run, signer=signer_for(run.parent / "other-home"))
        (run / "report.json").write_text(json.dumps(report, indent=2))
        return "receipt_report_mismatch"
    return "receipt_unreadable"


@pytest.mark.parametrize(
    "how", ["json", "dangling", "not_envelope", "unsigned", "mismatch"]
)
@pytest.mark.parametrize("authorized", [False, True])
def test_a_malformed_receipt_refuses_before_any_key_is_opened(
    tmp_path, monkeypatch, capsys, how, authorized
):
    from openadapt_flow.__main__ import main
    from openadapt_flow.offline_seal import seal_run

    def no_key(*_a, **_k):
        raise AssertionError("a key was opened for a receipt that can't be sealed")

    _signed(tmp_path)
    monkeypatch.setattr("openadapt_flow.cli_local_seal._signer", no_key)
    run = _run(tmp_path, "r3")
    code = _bad_receipt(run, how)
    with pytest.raises(LocalSealError) as exc:
        if authorized:
            seal_authorized(run, tmp_path / "auth", "r3", signer_factory=no_key)
        else:
            seal_run(run, signer_factory=no_key)
    assert exc.value.code == code
    argv = ["local-seal", "--home", str(tmp_path / "cli-home"), "run", str(run)]
    if authorized:
        argv += ["--authorization", str(tmp_path / "auth"), "--item", "r3"]
    assert main(argv) == 1
    assert code in capsys.readouterr().err
    assert not (tmp_path / "cli-home").exists()
    assert not (run / SEAL_FILE).exists()


def test_a_wrong_deployment_key_refuses_report_unreadable(
    tmp_path, monkeypatch, capsys
):
    import argparse

    from openadapt_flow import at_rest, cli_local_seal, crypto, sealed_set
    from openadapt_flow.offline_seal import seal_run
    from openadapt_flow.receipt_record import _report_bytes

    for name in (
        at_rest.OPT_OUT_ENV,
        at_rest.MODE_ENV,
        at_rest.ENCRYPT_ENV,
        crypto.ENV_KEY,
        sealed_set.RECORDING_ENV_KEY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(at_rest.HOME_ENV, str(tmp_path / "at-rest-home"))
    monkeypatch.setenv(crypto.ENV_KEY, "the-key-it-was-sealed-with")
    at_rest._reset_for_tests()
    try:
        home, signer = _signed(tmp_path)
        plain = _run(tmp_path, "plain")
        run = tmp_path / "runs" / "r3"
        with sealed_set.writing(run, "run", crypto.resolve_key(None)):
            sealed_set.write_bytes(
                run / "report.json", (plain / "report.json").read_bytes()
            )
        monkeypatch.setenv(crypto.ENV_KEY, "another-deployment-key")
        assert _report_bytes(run) is None
        for seal in (
            lambda: seal_authorized(run, tmp_path / "auth", "r3", signer, home=home),
            lambda: seal_run(run, signer=signer, home=home),
        ):
            with pytest.raises(LocalSealError) as exc:
                seal()
            assert exc.value.code == "report_unreadable"
        # The command itself, past the gate that refuses encrypted input.
        parser = argparse.ArgumentParser()
        cli_local_seal.register(parser.add_subparsers(dest="cmd"))
        fresh = tmp_path / "cli-home"
        for extra in ([], ["--authorization", str(tmp_path / "auth"), "--item", "r3"]):
            argv = ["local-seal", "--home", str(fresh), "run", str(run), *extra]
            args = parser.parse_args(argv)
            assert args.func(args) == 1
            assert "report_unreadable" in capsys.readouterr().err
        assert not fresh.exists()
        assert not (run / SEAL_FILE).exists()
    finally:
        at_rest._reset_for_tests()


def _report_as_envelope(run) -> None:
    """report.json replaced by another store's encrypted envelope of it."""
    from openadapt_flow import crypto

    plain = (run / "report.json").read_bytes()
    envelope = crypto.encrypt_bytes(plain, "another-store", aad=b"another-store")
    assert crypto.is_encrypted(envelope)
    (run / "report.json").write_bytes(envelope)


def test_an_encrypted_envelope_report_is_never_sealed(tmp_path):
    """Neither seal path, nor the on-prem sweep, signs the envelope's JSON."""
    from openadapt_flow.offline_seal import seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    home, signer = _signed(tmp_path)
    run = _run(tmp_path, "r3")
    _report_as_envelope(run)
    for seal in (
        lambda: seal_run(run, home=home),
        lambda: seal_run(run, signer=signer, home=home),
        lambda: seal_authorized(run, tmp_path / "auth", "r3", signer, home=home),
    ):
        with pytest.raises(LocalSealError) as exc:
            seal()
        assert exc.value.code == "report_unreadable"
    assert seal_unsealed_runs(tmp_path / "runs", home) == (0, ["r3: report_unreadable"])
    assert not (run / SEAL_FILE).exists()
