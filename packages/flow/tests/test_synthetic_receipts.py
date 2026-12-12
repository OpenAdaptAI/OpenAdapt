"""Runs on a synthetic app are signed with the demo key, never the Seal key.

A ``record/run/v1`` receipt has no field that marks a run as synthetic, and a
key's role comes from the receiver's registry. So a tutorial or ``replay
--demo-app`` receipt signed with this computer's Seal key would read like
proof about a real system to anyone who pins that key. These runs are signed
with a separate demo key: a receiver that pins this computer refuses them,
and one that pins the demo key (role ``demo``) gets a verdict that says it
checks only inside that demo.
"""

from __future__ import annotations

import base64
import json
import os
from contextlib import nullcontext
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from openadapt_types import receipt as r  # noqa: E402

from openadapt_flow import handoff as h  # noqa: E402
from openadapt_flow.offline_seal import demo_signer_for, signer_for  # noqa: E402
from openadapt_flow.receipt_record import (  # noqa: E402
    ReceiptRecordError,
    local_registry,
    receipt_after_run,
    verify_run_receipt,
    write_receipt_record,
)
from openadapt_flow.seal_keys import SoftwareSigner  # noqa: E402

from .test_handoff import REPORT  # noqa: E402


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "seal-home"
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(home))
    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)
    monkeypatch.delenv("OPENADAPT_RECEIPT", raising=False)
    return home


def _run(tmp_path: Path, name: str, *, synthetic: bool = False) -> Path:
    """A run folder; ``synthetic``: its report says it ran on a synthetic app."""
    run = tmp_path / name
    run.mkdir()
    report = {**REPORT, "synthetic_app": True} if synthetic else REPORT
    (run / "report.json").write_text(json.dumps(report, indent=2))
    return run


def _signer_ids(run: Path) -> list[str]:
    envelope = json.loads((run / "receipt.json").read_text())
    return [s["keyid"] for s in envelope["signatures"]]


def _demo_registry(home: Path) -> list[r.RoleKey]:
    entry = demo_signer_for(home).registry_entry()
    return r.parse_registry(
        {"schema": r.REGISTRY_SCHEMA, "keys": [{**entry, "role": "demo"}]}
    )


def test_a_synthetic_run_is_signed_by_the_demo_key_not_the_seal_key(home, tmp_path):
    run = _run(tmp_path, "run-tutorial")
    note = receipt_after_run(run, synthetic=True)
    assert note is not None and "demo key" in note and "proves nothing" in note

    seal, demo = signer_for(home), demo_signer_for(home)
    assert seal.key_id != demo.key_id
    assert _signer_ids(run) == [demo.key_id]

    # A receiver that pins this computer's key refuses it.
    refused = verify_run_receipt(run, local_registry(home))
    assert not refused.ok and refused.reason == "unknown_signer"
    # One that pins the demo key gets a demo verdict.
    shown = verify_run_receipt(run, _demo_registry(home))
    assert shown.ok and shown.demo
    assert shown.signer_lines == (r.SIGNER_LINES["demo"],)


def test_a_synthetic_handoff_says_demo_and_is_refused_by_a_real_pin(home, tmp_path):
    run = _run(tmp_path, "run-tutorial")
    receipt_after_run(run, synthetic=True)
    demo = demo_signer_for(home)
    doc = h.make_handoff({"outcome": "done"}, h.receipt_for_run(run), signer=demo)

    verdict = h.verify_handoff(doc, _demo_registry(home))
    assert verdict.ok and verdict.demo
    assert any("demo key" in line for line in verdict.what_this_proves)
    real = h.verify_handoff(doc, local_registry(home))
    assert real.reason == "unknown_signer"


def test_a_real_run_is_still_signed_by_the_seal_key(home, tmp_path):
    run = _run(tmp_path, "run-real")
    note = receipt_after_run(run)
    assert note is not None and "demo" not in note
    assert _signer_ids(run) == [signer_for(home).key_id]
    checked = verify_run_receipt(run, local_registry(home))
    assert checked.ok and not checked.demo and checked.outcome == "VERIFIED"


def test_a_configured_seal_key_never_signs_a_synthetic_run(home, tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    path = tmp_path / "configured.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    path.chmod(0o600)
    monkeypatch.setenv("OPENADAPT_SEAL_KEY", f"file:{path}")
    configured = signer_for(home)
    assert configured.source == "file"

    run = _run(tmp_path, "run-tutorial")
    receipt_after_run(run, synthetic=True)
    assert _signer_ids(run) == [demo_signer_for(home).key_id]
    assert configured.key_id not in _signer_ids(run)


def test_a_synthetic_run_refuses_any_other_signer(home, tmp_path):
    run = _run(tmp_path, "run-tutorial")
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    with pytest.raises(ReceiptRecordError, match="demo key"):
        write_receipt_record(run, signer=other, synthetic=True)
    assert not (run / "receipt.json").exists()


def test_the_demo_key_is_stable_and_private(home):
    first, again = demo_signer_for(home), demo_signer_for(home)
    assert first.key_id == again.key_id
    (pem,) = (home / "demo" / "keys").glob("*.pem")
    assert pem.stat().st_mode & 0o077 == 0


def test_a_demo_signature_beside_a_real_one_is_refused(home, tmp_path):
    """A demo receipt can't be upgraded by adding this computer's signature."""
    run = _run(tmp_path, "run-tutorial")
    receipt_after_run(run, synthetic=True)
    envelope = json.loads((run / "receipt.json").read_text())
    seal = signer_for(home)
    both = r.add_signature(envelope, seal.key_id, seal.sign)
    registry = _demo_registry(home) + local_registry(home)
    checked = r.verify_receipt(
        both,
        registry,
        openings=json.loads((run / "receipt.private.json").read_text()),
    )
    assert not checked.ok and checked.reason == "mixed_demo"
    # The payload still names the run's own report: nothing else changed.
    statement = json.loads(base64.b64decode(both["payload"]))
    assert statement["subject"][0]["name"] == "report.json"


def _replay(tmp_path: Path, monkeypatch, *, dispatched: bool) -> Path:
    """``replay --demo-app`` through the CLI; ``dispatched``: the demo app ran."""
    import openadapt_flow.__main__ as cli
    from openadapt_flow.ir import RunReport

    run = tmp_path / ("demo" if dispatched else "real")
    report = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
        synthetic_app=dispatched,  # what the replayer writes when it served it
    )

    def fake_replay(args):
        report.save(run)
        return cli._finish_replay(run, report, args)

    monkeypatch.setattr(cli, "_cmd_replay", fake_replay)
    cli.main(["replay", str(tmp_path / "unused"), "--demo-app", "--run-dir", str(run)])
    return run


def test_a_demo_app_replay_writes_no_machine_signed_seal(home, tmp_path, monkeypatch):
    run = _replay(tmp_path, monkeypatch, dispatched=True)
    assert _signer_ids(run) == [demo_signer_for(home).key_id]
    # The legacy seal.json has only this computer's Seal key, so none is written.
    assert not (run / "seal.json").exists()


def test_the_receipt_signer_follows_the_app_actually_dispatched(
    home, tmp_path, monkeypatch
):
    """--demo-app that never served the demo app is not signed as synthetic.

    The receipt follows the app actually dispatched; the legacy Seal hook
    reads the --demo-app flag as asked, so it writes no seal.json either way.
    """
    run = _replay(tmp_path, monkeypatch, dispatched=False)
    assert _signer_ids(run) == [signer_for(home).key_id]
    # --demo-app was asked for, so no legacy Seal with this computer's key.
    assert not (run / "seal.json").exists()


@pytest.mark.parametrize("backend", ["windows", "macos", "linux", "rdp", "citrix"])
def test_demo_app_is_refused_on_a_non_web_backend(tmp_path, monkeypatch, backend):
    """The bundled demo app is a web app: a desktop replay never runs as 'synthetic'."""
    import openadapt_flow.__main__ as cli
    from openadapt_flow.ir import Workflow

    def never(*_a, **_k):
        raise AssertionError("dispatched a desktop replay under --demo-app")

    monkeypatch.setattr(
        "openadapt_flow.ir.Workflow.load", lambda _b: Workflow(name="w", steps=[])
    )
    monkeypatch.setattr(cli, "_replay_desktop", never)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    args = cli.build_parser().parse_args(
        ["replay", str(bundle), "--demo-app", "--backend", backend]
        + ["--run-dir", str(tmp_path / "run")]
    )
    with pytest.raises(SystemExit, match="non-web backend"):
        cli._cmd_replay(args)


def _empty_bundle(tmp_path: Path, monkeypatch) -> Path:
    from openadapt_flow.ir import Workflow

    monkeypatch.setattr(
        "openadapt_flow.ir.Workflow.load", lambda _b: Workflow(name="w", steps=[])
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    return bundle


@pytest.mark.parametrize("demo_app", [True, False])
def test_a_refused_replay_never_machine_signs_an_earlier_demo_report(
    home, tmp_path, monkeypatch, demo_app
):
    """A replay refused before dispatch leaves a demo-signed run unsealed."""
    import openadapt_flow.__main__ as cli

    run = _run(tmp_path, "earlier-demo")
    assert receipt_after_run(run, synthetic=True)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    argv = ["replay", str(bundle), "--workers", "1", "--run-dir", str(run)]
    assert cli.main(argv + (["--demo-app"] if demo_app else [])) == 2
    assert not (run / "seal.json").exists()
    assert _signer_ids(run) == [demo_signer_for(home).key_id]


@pytest.mark.parametrize("pool", [["--workers", "2"], ["--readback-window", "2"]])
def test_demo_app_never_reaches_a_worker_pool(tmp_path, monkeypatch, capsys, pool):
    """--demo-app with a worklist pool is refused before any worker opens."""
    import openadapt_flow.__main__ as cli

    def never(*_a, **_k):
        raise AssertionError("dispatched a worklist pool under --demo-app")

    monkeypatch.setattr(cli, "_replay_worklist_pool", never)
    monkeypatch.setattr(cli, "_maybe_attest_pre_state", never)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    args = cli.build_parser().parse_args(
        ["replay", str(bundle), "--demo-app", *pool, "--run-dir", str(tmp_path / "r")]
    )
    assert cli._cmd_replay(args) == 2
    assert "REFUSED: --demo-app" in capsys.readouterr().out


def test_demo_app_with_a_target_is_refused_before_a_worker_pool(tmp_path, monkeypatch):
    import openadapt_flow.__main__ as cli

    def never(*_a, **_k):
        raise AssertionError("dispatched a worklist pool under --demo-app")

    monkeypatch.setattr(cli, "_replay_worklist_pool", never)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    args = cli.build_parser().parse_args(
        ["replay", str(bundle), "--demo-app", "--workers", "2"]
        + ["--url", "http://127.0.0.1:9", "--run-dir", str(tmp_path / "r")]
    )
    with pytest.raises(SystemExit, match="serves its own app"):
        cli._cmd_replay(args)


def test_a_refused_replay_never_seals_an_earlier_report_with_no_receipt(
    home, tmp_path, monkeypatch
):
    """With receipts off the earlier demo run has no receipt.json to point at it."""
    import openadapt_flow.__main__ as cli

    run = _run(tmp_path, "earlier-demo-receipt-off")
    bundle = _empty_bundle(tmp_path, monkeypatch)
    argv = ["replay", str(bundle), "--workers", "1", "--run-dir", str(run)]
    assert cli.main(argv) == 2
    assert not (run / "seal.json").exists()
    assert not (run / "receipt.json").exists()


def test_a_replay_that_fails_mid_run_still_seals_its_own_report(
    home, tmp_path, monkeypatch
):
    import openadapt_flow.__main__ as cli
    from openadapt_flow.ir import RunReport

    run = _run(tmp_path, "earlier")
    report = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="HALTED",
        results=[],
    )

    def fails_mid_run(args):
        report.save(run)  # this invocation's own report
        return 1

    monkeypatch.setattr(cli, "_cmd_replay", fails_mid_run)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    assert cli.main(["replay", str(bundle), "--run-dir", str(run)]) == 1
    seal = json.loads((run / "seal.json").read_text())
    assert seal["key_id"] == signer_for(home).key_id


def test_no_caller_of_seal_run_machine_signs_a_demo_signed_run(home, tmp_path):
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    demo = _run(runs, "demo-run", synthetic=True)
    older = _run(runs, "older-demo-run")  # its report predates the field
    real = _run(runs, "real-run")
    assert receipt_after_run(demo)  # the report alone picks the demo key
    assert _signer_ids(demo) == [demo_signer_for(home).key_id]
    assert receipt_after_run(older, synthetic=True)
    assert receipt_after_run(real)
    assert seal_unsealed_runs(runs, home) == (1, [])
    assert not (demo / "seal.json").exists()
    assert not (older / "seal.json").exists()
    assert (real / "seal.json").is_file()
    with pytest.raises(LocalSealError) as refused:
        seal_run(demo, home=home)
    assert refused.value.code == "synthetic_run"
    with pytest.raises(LocalSealError) as refused:
        seal_run(older, home=home)  # the demo-signed receipt alone refuses
    assert refused.value.code == "receipt_signed_elsewhere"
    assert not (demo / "seal.json").exists()


@pytest.mark.parametrize("where", ["flag", "config"])
def test_demo_app_refuses_a_secondary_surface(tmp_path, monkeypatch, capsys, where):
    """A second app's target would open beside the demo app under a demo receipt."""
    import openadapt_flow.__main__ as cli
    from openadapt_flow.ir import SurfaceSpec, Workflow

    def never(*_a, **_k):
        raise AssertionError("opened a browser under --demo-app with a second app")

    surfaces = [SurfaceSpec(id="main", kind="web"), SurfaceSpec(id="app_2", kind="web")]
    monkeypatch.setattr(
        "openadapt_flow.ir.Workflow.load",
        lambda _b: Workflow(name="w", steps=[], surfaces=surfaces),
    )
    monkeypatch.setattr("openadapt_flow.tutorial.start_demo_app_for_replay", never)
    monkeypatch.setattr(cli, "_build_surface_backends", never)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    argv = ["replay", str(bundle), "--demo-app", "--run-dir", str(tmp_path / "r")]
    if where == "flag":
        argv += ["--surface", "app_2=http://127.0.0.1:9/"]
    else:
        config = tmp_path / "deploy.yaml"
        config.write_text("surfaces:\n  app_2:\n    url: http://127.0.0.1:9/\n")
        argv += ["--config", str(config)]
    assert cli._cmd_replay(cli.build_parser().parse_args(argv)) == 2
    assert "REFUSED: --demo-app" in capsys.readouterr().out


def test_an_existing_seal_is_not_returned_over_a_demo_signed_receipt(home, tmp_path):
    """The idempotent return checks the receipt's signer first."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run

    run = _run(tmp_path, "sealed-then-demo")
    seal_run(run, home=home)
    # The receipt writer refuses a demo receipt beside this key's Seal ...
    assert receipt_after_run(run, synthetic=True) == (
        "receipt not written: sealed_elsewhere"
    )
    assert not (run / "receipt.json").exists()
    # ... so one copied in (or left by an older version) is the case here.
    demo = _run(tmp_path, "demo-twin")
    assert receipt_after_run(demo, synthetic=True)
    for name in ("receipt.json", "receipt.private.json"):
        (run / name).write_bytes((demo / name).read_bytes())
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_signed_elsewhere"


@pytest.mark.parametrize("content", ["{not json", "[]", '{"payload": 1}'])
def test_an_unreadable_receipt_is_never_read_as_unsigned(home, tmp_path, content):
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    run = _run(runs, "corrupt-receipt")
    (run / "receipt.json").write_text(content)
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_unreadable"
    assert seal_unsealed_runs(runs, home) == (
        0,
        ["corrupt-receipt: receipt_unreadable"],
    )
    assert not (run / "seal.json").exists()


def test_a_mixed_or_forged_receipt_is_signed_elsewhere(home, tmp_path):
    """The keyid strings are not trusted: each signature is checked."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run

    seal = signer_for(home)
    mixed = _run(tmp_path, "mixed")
    receipt_after_run(mixed, synthetic=True)
    envelope = json.loads((mixed / "receipt.json").read_text())
    both = r.add_signature(envelope, seal.key_id, seal.sign)
    (mixed / "receipt.json").write_text(json.dumps(both))

    forged = _run(tmp_path, "forged")
    receipt_after_run(forged, synthetic=True)
    envelope = json.loads((forged / "receipt.json").read_text())
    envelope["signatures"][0]["keyid"] = seal.key_id  # the demo key's signature
    (forged / "receipt.json").write_text(json.dumps(envelope))

    for run in (mixed, forged):
        with pytest.raises(LocalSealError) as refused:
            seal_run(run, home=home)
        assert refused.value.code == "receipt_signed_elsewhere"
        assert not (run / "seal.json").exists()


def test_a_demo_run_with_receipts_off_is_never_machine_signed(
    home, tmp_path, monkeypatch
):
    """The report's synthetic_app, not receipt.json, keeps the sweep off a demo run."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    monkeypatch.setenv("OPENADAPT_RECEIPT", "off")
    runs = tmp_path / "runs"
    runs.mkdir()
    demo = _run(runs, "demo-receipt-off", synthetic=True)
    assert receipt_after_run(demo) is None
    assert not (demo / "receipt.json").exists()
    assert seal_unsealed_runs(runs, home) == (0, [])
    with pytest.raises(LocalSealError) as refused:
        seal_run(demo, home=home)
    assert refused.value.code == "synthetic_run"
    assert not (demo / "seal.json").exists()


def test_demo_app_tells_the_replayer_the_app_is_synthetic(home, tmp_path, monkeypatch):
    """The report says synthetic_app from its first write: no file beside it."""
    from unittest import mock

    import openadapt_flow.__main__ as cli

    run = tmp_path / "demo-run"
    seen: list[bool] = []

    def demo_app(**_k):
        return "http://127.0.0.1:9/", lambda: None, None

    def build_and_run(*_a, **kwargs):
        seen.append(kwargs["synthetic_app"])
        raise RuntimeError("no replay in this test")

    monkeypatch.setattr("openadapt_flow.tutorial.start_demo_app_for_replay", demo_app)
    monkeypatch.setattr("playwright.sync_api.sync_playwright", mock.MagicMock())
    browser = mock.MagicMock()
    browser.new_page.return_value.url = "http://127.0.0.1:9/"
    monkeypatch.setattr(
        "openadapt_flow._browser_setup.launch_chromium", lambda *_a, **_k: browser
    )
    monkeypatch.setattr(
        "openadapt_flow.backends.playwright_backend.prepare_ws_guard", lambda _p: None
    )
    monkeypatch.setattr(
        "openadapt_flow.backends.factory.build_backend", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(cli, "_build_and_run_replayer", build_and_run)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    argv = ["replay", str(bundle), "--demo-app", "--run-dir", str(run)]
    with pytest.raises(RuntimeError, match="no replay"):
        cli._cmd_replay(cli.build_parser().parse_args(argv))
    assert seen == [True]
    assert not (run / ".synthetic_app").exists()  # no out-of-band file


def test_the_replayer_flag_reaches_the_report(tmp_path):
    """initial_run_report copies the replayer's synthetic_app into the report."""
    from types import SimpleNamespace

    from openadapt_flow.ir import RunReport, Workflow
    from openadapt_flow.run_invocation import initial_run_report

    workflow = Workflow(name="w", steps=[])
    replayer = SimpleNamespace(governed_authorization=None, _run_id="r1")
    plain = initial_run_report(replayer, workflow)
    assert plain.synthetic_app is False
    assert b"synthetic_app" not in plain.report_bytes()  # serialized as before
    replayer.synthetic_app = True
    report = initial_run_report(replayer, workflow)
    assert report.synthetic_app is True
    assert json.loads(report.report_bytes())["synthetic_app"] is True
    assert RunReport.model_validate_json(report.report_bytes()).synthetic_app


def test_a_settled_receipt_of_a_synthetic_report_uses_the_demo_key(
    home, tmp_path, monkeypatch
):
    """Settled resume and the pooled settle path read the report's own word."""
    from openadapt_flow.ir import RunReport
    from openadapt_flow.receipt_record import report_is_synthetic, save_settled_report

    monkeypatch.setenv("OPENADAPT_RECEIPT", "on")
    report = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
        synthetic_app=True,
    )
    run = tmp_path / "settled"
    save_settled_report(run, report)
    assert report_is_synthetic(run)
    assert _signer_ids(run) == [demo_signer_for(home).key_id]
    other = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    (run / "receipt.json").unlink()
    with pytest.raises(ReceiptRecordError, match="demo key"):
        write_receipt_record(run, signer=other)
    assert not (run / "receipt.json").exists()


def test_resume_keeps_a_synthetic_runs_provenance(tmp_path, monkeypatch):
    """A resumed run's replayer is told the app is synthetic before it runs."""
    import importlib
    from types import SimpleNamespace

    # The package exports resume(), which shadows the module's name.
    resume_mod = importlib.import_module("openadapt_flow.runtime.durable.resume")

    class Store:
        def read_pending(self):
            return SimpleNamespace(status="pending")

        def read_manifest(self):
            return SimpleNamespace(delivery_authority_kind="customer_local")

    seen: list[bool] = []

    def under_lease(_run, replayer, **_k):
        seen.append(getattr(replayer, "synthetic_app", False))

    class Coordinator:
        def __init__(self, *_a, **_k):
            self.store = Store()

        def lease(self, **_k):
            return nullcontext("token")

    monkeypatch.setattr(
        "openadapt_flow.runtime.durable.continuation.ContinuationCoordinator",
        Coordinator,
    )
    monkeypatch.setattr(resume_mod, "was_compensated", lambda _r: False)
    monkeypatch.setattr(resume_mod, "_resume_under_lease", under_lease)
    for synthetic in (True, False):
        replayer = SimpleNamespace()
        run = _run(tmp_path, f"paused-{synthetic}", synthetic=synthetic)
        resume_mod.resume(run, replayer)
        assert seen.pop() is synthetic


def test_a_refused_replay_never_seals_a_concurrent_writers_report(
    home, tmp_path, monkeypatch
):
    """report.json that appears during a refused command is not this command's."""
    import openadapt_flow.__main__ as cli

    run = tmp_path / "shared"
    run.mkdir()

    def refused_while_another_writes(args):
        (run / "report.json").write_text(json.dumps(REPORT, indent=2))
        return 2

    monkeypatch.setattr(cli, "_cmd_replay", refused_while_another_writes)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    assert cli.main(["replay", str(bundle), "--run-dir", str(run)]) == 2
    assert not (run / "seal.json").exists()


@pytest.mark.parametrize(
    "flags",
    [
        ["--api-base-url", "http://127.0.0.1:9/"],
        ["--api-actuator"],
        ["--config", "{config}"],
    ],
)
def test_demo_app_refuses_a_configured_api_actuator(
    tmp_path, monkeypatch, capsys, flags
):
    """An API actuator would write to a real endpoint under a demo receipt."""
    import openadapt_flow.__main__ as cli

    def never(*_a, **_k):
        raise AssertionError("started the demo app with an API actuator")

    monkeypatch.setattr("openadapt_flow.tutorial.start_demo_app_for_replay", never)
    config = tmp_path / "deploy.yaml"
    config.write_text("actuation:\n  api: true\n  base_url: http://127.0.0.1:9/\n")
    bundle = _empty_bundle(tmp_path, monkeypatch)
    argv = ["replay", str(bundle), "--demo-app", "--run-dir", str(tmp_path / "r")]
    argv += [f.format(config=config) for f in flags]
    assert cli._cmd_replay(cli.build_parser().parse_args(argv)) == 2
    assert "REFUSED: --demo-app" in capsys.readouterr().out


def test_triage_plan_with_run_dirs_reaches_its_handler(home, tmp_path):
    """--run-dir is repeatable on triage plan; the receipt hook leaves it alone."""
    import openadapt_flow.__main__ as cli
    from openadapt_flow.ir import RunReport

    run = tmp_path / "run"
    RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
    ).save(run)
    out = tmp_path / "plan.json"
    argv = ["triage", "plan", "--run-dir", str(run), "--mode", "not_gated"]
    assert cli.main(argv + ["--out", str(out)]) == 0
    assert out.is_file()
    assert not (run / "seal.json").exists()


def test_disabled_signing_never_opens_key_storage(tmp_path, monkeypatch):
    """With signing off, the post-command hook never touches the Seal home."""
    from openadapt_flow.ir import RunReport
    from openadapt_flow.receipt_record import after_run_notes

    blocker = tmp_path / "seal-home-is-a-file"
    blocker.write_text("")
    monkeypatch.setenv("OPENADAPT_SEAL_HOME", str(blocker))
    monkeypatch.setenv("OPENADAPT_LOCAL_SEAL", "off")
    monkeypatch.setenv("OPENADAPT_RECEIPT", "off")
    run = tmp_path / "run"
    RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
    ).save(run)
    (run / "receipt.json").write_text("{}")
    for run_dir in (run, tmp_path / "no-report"):
        assert after_run_notes(str(run_dir), include_receipt=False) == []
    assert blocker.is_file()


def test_a_dangling_receipt_link_is_never_read_as_no_receipt(home, tmp_path):
    from openadapt_flow.offline_seal import LocalSealError, seal_run

    run = _run(tmp_path, "dangling")
    (run / "receipt.json").symlink_to(tmp_path / "nowhere.json")
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_unreadable"
    assert not (run / "seal.json").exists()


def test_a_stale_own_receipt_for_another_report_refuses(home, tmp_path):
    """This key's receipt over other report bytes never stands for these bytes."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    run = _run(runs, "stale")
    assert receipt_after_run(run)  # this computer's key, over the first bytes
    (run / "report.json").write_text(json.dumps({**REPORT, "run_id": "other"}))
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_report_mismatch"
    # Not the demo key's run: the sweep says so instead of hiding it.
    assert seal_unsealed_runs(runs, home) == (0, ["stale: receipt_report_mismatch"])
    assert not (run / "seal.json").exists()


def test_a_receipt_of_ours_that_is_not_a_run_statement_is_reported(home, tmp_path):
    """A valid signature by this key over a non-receipt payload is not a receipt.

    Not another key's run, so the sweep reports it rather than staying quiet.
    """
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    run = _run(runs, "not-a-statement")
    seal = signer_for(home)
    payload = json.dumps({"_type": "something-else"}).encode()
    envelope = {
        "payloadType": r.PAYLOAD_TYPE,
        "payload": base64.b64encode(payload).decode(),
        "signatures": [
            {
                "keyid": seal.key_id,
                "sig": base64.b64encode(
                    seal.sign(r.pae(r.PAYLOAD_TYPE, payload))
                ).decode(),
            }
        ],
    }
    (run / "receipt.json").write_text(json.dumps(envelope))
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_unreadable"
    assert seal_unsealed_runs(runs, home) == (
        0,
        ["not-a-statement: receipt_unreadable"],
    )


def test_seal_run_seals_only_the_digest_it_was_given(home, tmp_path):
    import hashlib

    from openadapt_flow.offline_seal import LocalSealError, seal_run

    run = _run(tmp_path, "toctou")
    raw = (run / "report.json").read_bytes()
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home, expected_report_sha256="0" * 64)
    assert refused.value.code == "report_changed"
    assert not (run / "seal.json").exists()
    seal = seal_run(
        run, home=home, expected_report_sha256=hashlib.sha256(raw).hexdigest()
    )
    assert seal.subject_sha256 == hashlib.sha256(raw).hexdigest()


def test_report_ownership_never_outlives_one_invocation(home, tmp_path, monkeypatch):
    """A second main() in the same process doesn't inherit the first one's writes."""
    import openadapt_flow.__main__ as cli
    from openadapt_flow import report_writes
    from openadapt_flow.ir import RunReport

    run = tmp_path / "run"
    report = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
    )
    writes = [True]

    def replay(_args):
        if writes.pop() if writes else False:
            report.save(run)
        return 0

    monkeypatch.setattr(cli, "_cmd_replay", replay)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    argv = ["replay", str(bundle), "--run-dir", str(run)]
    assert cli.main(argv) == 0
    assert (run / "seal.json").is_file()  # its own report
    (run / "seal.json").unlink()
    assert cli.main(argv) == 0  # wrote nothing this time
    assert not (run / "seal.json").exists()
    assert not report_writes.written_here(run, report.report_bytes())


def test_a_report_that_failed_to_write_is_not_owned(tmp_path, monkeypatch):
    from openadapt_flow import report_writes
    from openadapt_flow.ir import RunReport

    report = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
    )

    def fails(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(report_writes, "write_atomically", fails)
    with report_writes.invocation():
        with pytest.raises(OSError, match="disk full"):
            report.save(tmp_path / "run")
        assert not report_writes.written_here(tmp_path / "run", report.report_bytes())


def test_replay_without_run_dir_records_the_default_folder(tmp_path, monkeypatch):
    """The post-command Seal reads args.run_dir, so replay fills in the default."""
    import openadapt_flow.__main__ as cli

    default = tmp_path / "runs" / "default"
    monkeypatch.setattr(cli, "_default_run_dir", lambda: default)
    bundle = _empty_bundle(tmp_path, monkeypatch)
    args = cli.build_parser().parse_args(["replay", str(bundle), "--workers", "1"])
    assert args.run_dir is None
    cli._cmd_replay(args)
    assert args.run_dir == str(default)


def test_one_unreadable_encrypted_run_never_stops_the_sweep(
    home, tmp_path, monkeypatch
):
    from openadapt_flow import offline_seal, sealed_set
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    broken = _run(runs, "a-unfinished-encrypted")
    real = _run(runs, "b-real")
    original = offline_seal.seal_run

    def seal_run(run, **kwargs):
        if Path(run) == broken:
            raise sealed_set.SealedSetError("the encrypted run is not finished")
        return original(run, **kwargs)

    monkeypatch.setattr(offline_seal, "seal_run", seal_run)
    sealed, errors = seal_unsealed_runs(runs, home)
    assert sealed == 1 and errors == ["a-unfinished-encrypted: SealedSetError"]
    assert (real / "seal.json").is_file()


def test_overlapping_invocations_never_claim_each_others_reports(tmp_path):
    """Two invocations in two threads: neither sees nor erases the other's writes."""
    import threading

    from openadapt_flow import report_writes

    run, payload = tmp_path / "run", b'{"run": "a"}'
    a_in, b_in, a_noted, b_out = (threading.Event() for _ in range(4))
    seen: dict[str, bool] = {}

    def first() -> None:
        with report_writes.invocation():
            a_in.set()
            b_in.wait(5)
            report_writes.note(run, payload)
            a_noted.set()
            b_out.wait(5)
            seen["a_after_b_exit"] = report_writes.written_here(run, payload)

    def second() -> None:
        a_in.wait(5)
        with report_writes.invocation():
            b_in.set()
            a_noted.wait(5)
            seen["b_sees_a"] = report_writes.written_here(run, payload)
        b_out.set()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert seen == {"b_sees_a": False, "a_after_b_exit": True}


def _synthetic_manifest(run: Path) -> None:
    """The durable manifest a demo run writes when it starts, and nothing else."""
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore, RunManifest

    manifest = RunManifest(workflow_name="w", bundle_dir=str(run), synthetic_app=True)
    CheckpointStore(run).write_manifest(manifest)


def test_the_manifest_keeps_synthetic_provenance_without_a_report(tmp_path):
    """A pause saved before report.json still says the run was synthetic."""
    from openadapt_flow.receipt_record import report_is_synthetic
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore, RunManifest

    run = tmp_path / "paused-before-report"
    run.mkdir()
    _synthetic_manifest(run)
    assert not (run / "report.json").exists()
    assert report_is_synthetic(run)
    assert CheckpointStore(run).read_manifest().synthetic_app is True
    plain = RunManifest(workflow_name="w", bundle_dir=str(run))
    assert "synthetic_app" not in plain.model_dump()  # serialized as before


def test_a_durable_run_writes_synthetic_app_into_its_manifest(tmp_path):
    from openadapt_flow.ir import Workflow
    from openadapt_flow.runtime.durable import DurableRun
    from openadapt_flow.runtime.durable.checkpoint import CheckpointStore

    bundle = tmp_path / "bundle"
    Workflow(name="w", steps=[]).save(bundle)
    for synthetic in (True, False):
        run = tmp_path / f"durable-{synthetic}"
        DurableRun(
            run,
            run_id=f"r-{synthetic}",
            workflow_name="w",
            bundle_dir=bundle,
            params={},
            worklists={},
            synthetic_app=synthetic,
        )
        assert CheckpointStore(run).read_manifest().synthetic_app is synthetic


def test_resume_keeps_provenance_when_the_report_was_never_saved(tmp_path, monkeypatch):
    import importlib
    from types import SimpleNamespace

    resume_mod = importlib.import_module("openadapt_flow.runtime.durable.resume")

    class Store:
        def read_pending(self):
            return SimpleNamespace(status="pending")

        def read_manifest(self):
            return SimpleNamespace(
                delivery_authority_kind="customer_local", synthetic_app=True
            )

    seen: list[bool] = []

    class Coordinator:
        def __init__(self, *_a, **_k):
            self.store = Store()

        def lease(self, **_k):
            return nullcontext("token")

    monkeypatch.setattr(
        "openadapt_flow.runtime.durable.continuation.ContinuationCoordinator",
        Coordinator,
    )
    monkeypatch.setattr(resume_mod, "was_compensated", lambda _r: False)
    monkeypatch.setattr(
        resume_mod,
        "_resume_under_lease",
        lambda _r, replayer, **_k: seen.append(replayer.synthetic_app),
    )
    run = tmp_path / "paused"
    run.mkdir()
    resume_mod.resume(run, SimpleNamespace())
    assert seen == [True]


def test_a_report_saved_after_a_synthetic_pause_is_never_machine_signed(home, tmp_path):
    """The resumed report lost its flag; the manifest still refuses the Seal key."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run

    run = _run(tmp_path, "resumed")  # an unflagged report
    _synthetic_manifest(run)
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "synthetic_run"
    assert receipt_after_run(run)
    assert _signer_ids(run) == [demo_signer_for(home).key_id]
    assert not (run / "seal.json").exists()


@pytest.mark.parametrize("link", [False, True])
def test_a_legacy_demo_folder_is_never_machine_signed(home, tmp_path, link):
    """An R5 demo folder with receipts off: .synthetic_app, an unflagged report."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    run = _run(runs, "legacy-demo")
    marker = run / ".synthetic_app"
    if link:
        marker.symlink_to(tmp_path / "nowhere")
    else:
        marker.write_text("")
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "synthetic_run"
    assert seal_unsealed_runs(runs, home) == (0, [])
    assert not (run / "seal.json").exists()
    assert os.path.lexists(marker)  # read, never rewritten


def _encrypted_env(tmp_path: Path, monkeypatch) -> None:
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
    at_rest._reset_for_tests()


def _encrypted_run(root: Path, name: str, *, synthetic: bool = False) -> Path:
    from openadapt_flow import crypto, sealed_set

    run = root / name
    report = {**REPORT, "synthetic_app": True} if synthetic else REPORT
    with sealed_set.writing(run, "run", crypto.resolve_key(None)):
        sealed_set.write_bytes(run / "report.json", json.dumps(report).encode())
    assert not (run / "report.json").exists()
    return run


def test_the_sweep_seals_a_finalized_encrypted_run(home, tmp_path, monkeypatch):
    from openadapt_flow import at_rest
    from openadapt_flow.onprem_service import seal_unsealed_runs

    _encrypted_env(tmp_path, monkeypatch)
    try:
        runs = tmp_path / "runs"
        runs.mkdir()
        real = _encrypted_run(runs, "a-encrypted")
        demo = _encrypted_run(runs, "b-encrypted-demo", synthetic=True)
        assert seal_unsealed_runs(runs, home) == (1, [])
        assert (real / "seal.json").is_file()
        assert not (demo / "seal.json").exists()
    finally:
        at_rest._reset_for_tests()


def _unfinished_encrypted_run(root: Path, name: str) -> Path:
    from openadapt_flow import crypto, sealed_set

    run = root / name
    with pytest.raises(RuntimeError, match="stopped"):
        with sealed_set.writing(run, "run", crypto.resolve_key(None)):
            sealed_set.write_bytes(run / "report.json", json.dumps(REPORT).encode())
            raise RuntimeError("stopped before the set was finished")
    with pytest.raises(sealed_set.SealedSetError):
        sealed_set.is_file(run / "report.json")
    return run


def test_the_sweep_reports_an_unfinished_encrypted_run_and_goes_on(
    home, tmp_path, monkeypatch
):
    from openadapt_flow import at_rest
    from openadapt_flow.onprem_service import seal_unsealed_runs

    _encrypted_env(tmp_path, monkeypatch)
    try:
        runs = tmp_path / "runs"
        runs.mkdir()
        _unfinished_encrypted_run(runs, "a-unfinished")
        real = _run(runs, "b-real")
        assert seal_unsealed_runs(runs, home) == (1, ["a-unfinished: SealedSetError"])
        assert (real / "seal.json").is_file()
    finally:
        at_rest._reset_for_tests()


def test_an_unfinished_encrypted_set_never_raises_from_the_after_run_hooks(
    home, tmp_path, monkeypatch
):
    """The CLI's exit code is the run's: a receipt or Seal lookup never raises."""
    from openadapt_flow import at_rest
    from openadapt_flow.offline_seal import seal_after_run

    _encrypted_env(tmp_path, monkeypatch)
    try:
        run = _unfinished_encrypted_run(tmp_path, "unfinished")
        assert receipt_after_run(run) == "receipt not written: SealedSetError"
        assert seal_after_run(run) == "offline seal not written: SealedSetError"
    finally:
        at_rest._reset_for_tests()


def test_an_unsigned_receipt_is_reported_by_the_sweep(home, tmp_path):
    """No signature is a broken receipt, not another key's: the sweep says so."""
    from openadapt_flow.offline_seal import LocalSealError, seal_run
    from openadapt_flow.onprem_service import seal_unsealed_runs

    runs = tmp_path / "runs"
    runs.mkdir()
    run = _run(runs, "unsigned")
    assert receipt_after_run(run)
    envelope = json.loads((run / "receipt.json").read_text())
    envelope["signatures"] = []
    (run / "receipt.json").write_text(json.dumps(envelope))
    with pytest.raises(LocalSealError) as refused:
        seal_run(run, home=home)
    assert refused.value.code == "receipt_unreadable"
    assert seal_unsealed_runs(runs, home) == (0, ["unsigned: receipt_unreadable"])
    assert not (run / "seal.json").exists()


@pytest.mark.parametrize("how", ["report", "marker", "manifest"])
def test_local_seal_run_refuses_a_synthetic_run_without_key_access(
    tmp_path, monkeypatch, capsys, how
):
    from openadapt_flow.__main__ import main

    monkeypatch.delenv("OPENADAPT_SEAL_KEY", raising=False)
    monkeypatch.delenv("OPENADAPT_SEAL_KEY_FILE", raising=False)

    def no_key(*_a, **_k):
        raise AssertionError("a key was opened for a synthetic run")

    monkeypatch.setattr("openadapt_flow.offline_seal.signer_for", no_key)
    monkeypatch.setattr("openadapt_flow.offline_seal.demo_signer_for", no_key)
    run = _run(tmp_path, "demo", synthetic=how == "report")
    if how == "marker":
        (run / ".synthetic_app").write_text("")
    elif how == "manifest":
        _synthetic_manifest(run)
    seal_home = tmp_path / "seal-home"
    assert main(["local-seal", "--home", str(seal_home), "run", str(run)]) == 1
    assert "synthetic_run" in capsys.readouterr().err
    assert not seal_home.exists()
    assert not (run / "seal.json").exists()


def test_the_tutorial_never_signs_a_report_put_in_place_of_its_own(
    home, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from openadapt_flow import tutorial
    from openadapt_flow.ir import RunReport

    run_dir = tmp_path / "run"
    ran = RunReport(
        workflow_name="w",
        started_at="2026-12-09T00:00:00Z",
        execution_outcome="VERIFIED",
        results=[],
        synthetic_app=True,
    )

    def run_workflow(**_k):
        ran.save(run_dir)
        replaced = ran.model_copy(update={"workflow_name": "replaced"})
        (run_dir / "report.json").write_bytes(replaced.report_bytes())
        return ran

    monkeypatch.setattr(
        "openadapt_flow.mockmed.fault_server.serve",
        lambda: ("http://127.0.0.1:1", None, lambda: None),
    )
    monkeypatch.setattr(tutorial, "record_tutorial", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "openadapt_flow.compiler.compile_recording", lambda *_a, **_k: object()
    )
    monkeypatch.setattr(
        tutorial, "consequential_step", lambda _w: SimpleNamespace(effects=[], id="s1")
    )
    monkeypatch.setattr(tutorial, "certify_tutorial", lambda _w: None)
    monkeypatch.setattr(tutorial, "run_tutorial_workflow", run_workflow)
    monkeypatch.setattr(
        "openadapt_flow.report.render_run_report", lambda *_a, **_k: None
    )
    monkeypatch.setattr(tutorial, "_records", lambda _u: [])
    tutorial._run_tutorial_stages(
        tmp_path,
        recording_dir=tmp_path / "recording",
        bundle_dir=tmp_path / "bundle",
        run_dir=run_dir,
        headed=False,
        visible=False,
        name="w",
        emit_receipt=False,
        interactive_record=False,
        delay=0.0,
        say=lambda _line: None,
        break_it=False,
    )
    assert not (run_dir / "receipt.json").exists()
