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
