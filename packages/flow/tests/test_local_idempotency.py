"""A local run reserves the deployment's idempotency key before it acts (#2810).

The kill test runs the real ``openadapt-flow replay`` command (the path ``run``
delegates to) in a child process against the MockMed record server, a real
HTTP app in this process. The child's backend saves through the app's HTTP API
(the stand-in for the Save click) and then SIGKILLs its own process, right
after the save landed. Then:

* a durable resume of the killed run refuses to deliver again;
* a fresh run of the same bundle with the same key is refused before it acts;
* a fresh run with another key saves again, so the refusal above is the
  ledger's, not something the app does on its own.

The store is read over HTTP after each step: one record until the last run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from openadapt_flow.deployment import IdempotencySection
from openadapt_flow.ir import ActionKind, Step, Workflow
from openadapt_flow.local_idempotency import (
    LEDGER_NAMESPACE,
    LocalIdempotencyError,
    bind_local_idempotency,
    default_ledger_path,
    local_idempotency,
)
from openadapt_flow.mockmed.fault_server import serve as fault_serve
from openadapt_flow.runtime.effects import Effect, EffectKind
from tests._rest_read_contract_fixtures import mockmed_effects_yaml

KEY_ENV = "OA_TEST_LOCAL_IDEMPOTENCY_KEY"

# The child: the real CLI, with only the GUI backend replaced by one that saves
# over the app's HTTP API. ``kill`` SIGKILLs the process right after the save.
CHILD = """
import os, signal, sys
import requests
import openadapt_flow.backends.factory as factory
from openadapt_flow.__main__ import main
from tests.test_replayer import FakeBackend

url, mode = sys.argv[1], sys.argv[2]

class SavingBackend(FakeBackend):
    def press(self, key):
        super().press(key)
        requests.post(
            url + "/api/encounter",
            json={"patient_id": "p1", "type": "Triage", "note": "n"},
            timeout=5,
        )
        if mode == "kill":
            os.kill(os.getpid(), signal.SIGKILL)

factory.build_backend = lambda cfg, page=None: SavingBackend()
sys.exit(main(sys.argv[3:]))
"""


def _records(url: str) -> list[dict]:
    return requests.get(f"{url}/api/db", timeout=5).json()["records"]


@pytest.fixture
def mockmed():
    url, _db, stop = fault_serve()
    try:
        yield url.rstrip("/")
    finally:
        stop()


def _bundle(tmp_path: Path) -> Path:
    bundle = tmp_path / "bundle"
    Workflow(
        name="save-triage",
        steps=[
            Step(
                id="save",
                intent="save Triage",
                action=ActionKind.KEY,
                key="Enter",
                risk="irreversible",
                effects=[
                    Effect(
                        kind=EffectKind.RECORD_WRITTEN,
                        match={"patient_id": "p1", "type": "Triage"},
                        expected_count=1,
                        count_new_only=True,
                        risk="irreversible",
                        timeout_s=1.0,
                    )
                ],
            )
        ],
    ).save(bundle)
    return bundle


def _config(tmp_path: Path, url: str) -> Path:
    config = tmp_path / "deployment.yaml"
    config.write_text(
        "backend:\n  kind: windows\n  agent_url: http://127.0.0.1:9\n"
        "effects:\n" + mockmed_effects_yaml(url) + "idempotency:\n"
        f"  key_env: {KEY_ENV}\n"
        f"  ledger_path: {tmp_path / 'ledger' / 'idempotency.sqlite'}\n",
        encoding="utf-8",
    )
    return config


def _replay(tmp_path, url, run_dir, *, key, mode="save"):
    from tests.conftest import _isolation_env

    package = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in _isolation_env(tmp_path).items() if v is not None}
    env.update(
        PATH=os.defpath,
        HOME=str(tmp_path / "home"),
        OPENADAPT_HOME=str(tmp_path / "openadapt-home"),
        PYTHONDONTWRITEBYTECODE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONPATH=os.pathsep.join(
            [str(package)]
            + [str(package.parent / p) for p in ("types", "kernel/src", "privacy")]
            + [os.environ.get("PYTHONPATH", "")]
        ),
        OPENADAPT_DURABLE_AUTHORITY_DB=str(tmp_path / ".durable-authority.sqlite3"),
        **{KEY_ENV: key},
    )
    argv = [
        "replay",
        str(tmp_path / "bundle"),
        "--config",
        str(tmp_path / "deployment.yaml"),
        "--run-dir",
        str(run_dir),
        "--durable",
    ]
    return subprocess.run(
        [sys.executable, "-c", CHILD, url, mode, *argv],
        cwd=package,
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )


def test_a_killed_save_is_not_repeated_by_resume_or_a_fresh_run(tmp_path, mockmed):
    import signal

    from openadapt_flow.ir import RunReport
    from openadapt_flow.runtime.durable import StateDiverged, resume
    from openadapt_flow.runtime.effects import RestRecordVerifier
    from openadapt_flow.runtime.replayer import Replayer
    from tests._rest_read_contract_fixtures import mockmed_rest_read_kwargs
    from tests.test_durable_runtime import _approval, _vision_ok
    from tests.test_replayer import FakeBackend

    _bundle(tmp_path)
    _config(tmp_path, mockmed)

    killed = _replay(tmp_path, mockmed, tmp_path / "run-1", key="op-1", mode="kill")
    assert killed.returncode == -signal.SIGKILL, killed.stderr.decode()[-2000:]
    assert len(_records(mockmed)) == 1

    # (a) Resume the killed run: it holds the save it can't prove, never resends.
    contender = FakeBackend()
    with pytest.raises(StateDiverged, match="first_local_delivery_held"):
        resume(
            tmp_path / "run-1",
            Replayer(
                contender,
                vision=_vision_ok(),
                effect_verifier=RestRecordVerifier(
                    mockmed, **mockmed_rest_read_kwargs()
                ),
                durable=True,
            ),
            approval=_approval(tmp_path / "bundle", tmp_path / "run-1"),
        )
    assert contender.actions == []
    assert len(_records(mockmed)) == 1

    # (b) A fresh run of the same operation is refused before it acts.
    fresh = _replay(tmp_path, mockmed, tmp_path / "run-2", key="op-1")
    assert fresh.returncode != 0, fresh.stdout.decode()[-2000:]
    assert len(_records(mockmed)) == 1
    from openadapt_flow import sealed_set

    report = RunReport.model_validate_json(
        sealed_set.read_text(tmp_path / "run-2" / "report.json")
    )
    assert report.idempotent_replay is True
    assert [r.step_id for r in report.results] == ["<idempotency>"]

    # (c) Control: another key saves again, so (b) was the ledger's refusal.
    other = _replay(tmp_path, mockmed, tmp_path / "run-3", key="op-2")
    assert len(_records(mockmed)) == 2, other.stdout.decode()[-2000:]


def test_no_key_env_means_no_ledger(monkeypatch) -> None:
    assert local_idempotency(IdempotencySection()) is None


def test_an_unset_key_refuses(monkeypatch) -> None:
    monkeypatch.delenv(KEY_ENV, raising=False)
    with pytest.raises(LocalIdempotencyError, match=KEY_ENV):
        local_idempotency(IdempotencySection(key_env=KEY_ENV))


def test_the_ledger_lives_under_openadapt_home_by_default(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENADAPT_HOME", str(tmp_path))
    monkeypatch.setenv(KEY_ENV, "op-1")
    bound = local_idempotency(IdempotencySection(key_env=KEY_ENV))
    assert bound is not None and bound.key == "op-1"
    assert default_ledger_path() == tmp_path / "flow" / "idempotency.sqlite"
    assert bound.ledger.namespace == LEDGER_NAMESPACE
    replayer = SimpleNamespace()
    assert bound.arm(replayer) == {"idempotency_key": "op-1"}
    assert replayer.idempotency_ledger is bound.ledger


def _args(**over):
    return SimpleNamespace(**{"workers": None, "readback_window": None, **over})


def _cfg(key_env=KEY_ENV):
    from openadapt_flow.deployment import DeploymentConfig

    return DeploymentConfig(idempotency=IdempotencySection(key_env=key_env))


def test_managed_and_qualification_runs_keep_their_own_ledgers(monkeypatch):
    monkeypatch.setenv(KEY_ENV, "op-1")
    args = _args(_delivery_authority_kind="cloud_runner")
    bind_local_idempotency(args, _cfg(), None)
    assert args._local_idempotency is None
    args = _args()
    bind_local_idempotency(args, _cfg(), {"case": "x"})
    assert args._local_idempotency is None


def test_an_unset_key_refuses_the_run_before_it_starts(monkeypatch, capsys):
    monkeypatch.delenv(KEY_ENV, raising=False)
    with pytest.raises(SystemExit, match="Nothing was executed"):
        bind_local_idempotency(_args(), _cfg(), None)


def test_a_worklist_pool_with_one_key_is_refused(monkeypatch):
    monkeypatch.setenv(KEY_ENV, "op-1")
    with pytest.raises(SystemExit, match="worklist pool"):
        bind_local_idempotency(_args(workers=2), _cfg(), None)
