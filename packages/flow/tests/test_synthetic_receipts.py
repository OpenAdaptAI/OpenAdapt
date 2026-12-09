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


def _run(tmp_path: Path, name: str) -> Path:
    run = tmp_path / name
    run.mkdir()
    (run / "report.json").write_text(json.dumps(REPORT, indent=2))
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
    )
    report.save(run)

    def fake_replay(args):
        if dispatched:
            args._demo_app_dispatched = True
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
    demo = _run(runs, "demo-run")
    real = _run(runs, "real-run")
    assert receipt_after_run(demo, synthetic=True)
    assert receipt_after_run(real)
    assert seal_unsealed_runs(runs, home) == (1, [])
    assert not (demo / "seal.json").exists()
    assert (real / "seal.json").is_file()
    with pytest.raises(LocalSealError) as refused:
        seal_run(demo, home=home)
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
