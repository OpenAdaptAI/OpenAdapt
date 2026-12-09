"""One answer to "was this run synthetic?", wherever it is asked.

A projected report that says ``synthetic_app`` stays on the demo key; the
report model and the signer choice read the flag by one rule; a receipt is
never signed through a writer whose header is stale; a stored demo seal keeps
its own issuer after the demo key changes; and ``local-seal run`` names a
missing report as ``seal_run`` does.
"""

from __future__ import annotations

import json
import shutil

import pytest
from pydantic import ValidationError

pytest.importorskip("cryptography")

from openadapt_flow import at_rest, crypto, sealed_set  # noqa: E402
from openadapt_flow.ir import RunReport  # noqa: E402
from openadapt_flow.offline_seal import (  # noqa: E402
    LocalSealError,
    is_synthetic_run_report,
    seal_run,
)

from .test_synthetic_receipts import _encrypted_env, _encrypted_run  # noqa: E402


def test_a_projected_synthetic_report_stays_on_the_demo_key():
    from openadapt_flow.execute.dispatch import project_run_report

    report = RunReport(
        workflow_name="w",
        started_at="2026-01-01T00:00:00Z",
        synthetic_app=True,
    )
    result = project_run_report(report, workflow_digest="sha256:" + "0" * 64)
    assert result.demo_app is True
    plain = RunReport(workflow_name="w", started_at="2026-01-01T00:00:00Z")
    assert (
        project_run_report(plain, workflow_digest="sha256:" + "0" * 64).demo_app
        is False
    )


@pytest.mark.parametrize(
    "value", ["true", "false", '"true"', '"false"', "1", "0", "null", '"maybe"', "[]"]
)
def test_the_report_model_and_the_signer_choice_read_one_flag(value):
    raw = (
        '{"workflow_name":"w","started_at":"2026-01-01T00:00:00Z",'
        f'"synthetic_app":{value}}}'
    ).encode()
    try:
        model = RunReport.model_validate_json(raw).synthetic_app
    except ValidationError:
        model = None  # refused: no reader may call it synthetic
    from openadapt_flow.offline_seal import parse_report

    try:
        parse_report(raw)
        parsed = True
    except ValueError:
        parsed = False
    # Both accept, or both refuse; accepted, they say the same.
    assert parsed is (model is not None)
    assert is_synthetic_run_report(raw) is (model is True)


@pytest.fixture
def encrypted(tmp_path, monkeypatch):
    _encrypted_env(tmp_path, monkeypatch)
    yield
    at_rest._reset_for_tests()


def test_a_receipt_is_never_signed_through_a_stale_writer(
    tmp_path, monkeypatch, encrypted
):
    from openadapt_flow import offline_seal
    from openadapt_flow.receipt_record import receipt_after_run

    run = _encrypted_run(tmp_path, "finished")
    writer = sealed_set.SealedSetWriter(
        run, "run", crypto.resolve_key(None), resume=True
    )
    header = run / sealed_set.HEADER
    header.write_bytes(json.dumps(json.loads(header.read_bytes()), indent=4).encode())
    calls: list[str] = []

    def counting(*args, **kwargs):
        calls.append("opened")
        raise AssertionError("a key was opened for a report it can't trust")

    monkeypatch.setattr(offline_seal, "signer_for", counting)
    monkeypatch.setattr(offline_seal, "demo_signer_for", counting)
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(tmp_path / "home"))
    sealed_set.register_writer(writer)
    try:
        note = receipt_after_run(run)
    finally:
        sealed_set.unregister_writer(writer)
    assert note == "receipt not written: report_unreadable"
    assert calls == []


def test_a_stored_demo_seal_keeps_its_issuer_after_the_demo_key_changes(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from openadapt_flow.execute.app import create_app
    from openadapt_flow.execute.keys import DEMO_KEY_DIR, key_dir
    from openadapt_flow.mockmed.execute_seed import mockmed_admissions

    from .test_execute_ref import _client, _request

    client, store = _client(tmp_path)
    accepted = client.post("/v1/executions", json=_request()).json()
    old_demo = store.demo_fingerprint
    receipt = client.get(f"/v1/executions/{accepted['execution_id']}/receipt")
    receipt_id = receipt.json()["receipt_id"]

    shutil.rmtree(key_dir(tmp_path / DEMO_KEY_DIR))  # the demo key changes
    app = create_app(
        tmp_path,
        token="test-token",
        seed_admissions=mockmed_admissions(),
        process_inline=True,
    )
    fresh = TestClient(app)
    fresh.headers["Authorization"] = "Bearer test-token"
    assert app.state.execute.demo_fingerprint != old_demo

    seal = fresh.get(f"/seals/{receipt_id}?format=json")
    assert seal.json()["issuer_key_fingerprint"] == old_demo
    assert seal.headers["X-OpenAdapt-Issuer-Fingerprint"] == old_demo
    assert seal.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"
    page = fresh.get(f"/seals/{receipt_id}", headers={"accept": "text/html"})
    assert page.headers["X-OpenAdapt-Issuer-Fingerprint"] == old_demo
    assert page.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"
    again = fresh.get(f"/v1/executions/{accepted['execution_id']}/receipt")
    assert again.headers["X-OpenAdapt-Issuer-Fingerprint"] == old_demo
    assert again.headers["X-OpenAdapt-Demo"] == "synthetic-demo-app"


def test_local_seal_run_names_a_missing_report_as_seal_run_does(tmp_path, capsys):
    from openadapt_flow.__main__ import main

    run = tmp_path / "no-report"
    run.mkdir()
    with pytest.raises(LocalSealError) as exc:
        seal_run(run, home=tmp_path / "home")
    assert exc.value.code == "report_missing"
    assert main(["local-seal", "--home", str(tmp_path / "home"), "run", str(run)]) == 1
    assert "report_missing" in capsys.readouterr().err
