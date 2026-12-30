"""A real ``run --durable`` killed by its parent never saves twice (#2810).

``test_local_idempotency.py`` kills the ``replay`` command from inside its own
fake GUI backend. This module closes the rest of #2810's suggested test:

* the child is the real ``openadapt-flow run --durable`` command, unpatched;
  its one step saves through the API actuator, a real HTTP POST to a record
  app served by this process;
* the parent sends SIGKILL while the app holds that POST, either right after
  the record is committed or right before it would be;
* the resume is the real ``openadapt-flow resume`` command.

After each kill: (a) the resume refuses to deliver again, and (b) a fresh run
of the same bundle with the same ``idempotency.key_env`` key is refused before
it acts. The store is read after each step. A last run with another key saves,
so (b) was the ledger's refusal, not something the app does on its own.
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from openadapt_flow import sealed_set
from openadapt_flow.ir import ActionKind, ApiBinding, RunReport, Step, Workflow
from openadapt_flow.local_idempotency import LEDGER_NAMESPACE
from openadapt_flow.runtime.effects import Effect, EffectKind
from openadapt_flow.transaction import IdempotencyLedger

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGKILL")

KEY_ENV = "OA_TEST_SIGKILL_IDEMPOTENCY_KEY"
RECORD = {"patient_id": "p1", "type": "Triage"}
# A cold interpreter imports the whole CLI before it reaches the save.
CHILD_START_S = 120


class RecordApp:
    """A record app over HTTP whose first create can be held for a kill.

    ``cut="after_write"`` commits the record, then holds the response;
    ``cut="before_write"`` holds the request and never commits it. Either
    way the parent kills the child while it waits, then releases the hold.
    ``GET /api/db`` copies every row under the lock, so the verifier's
    ``records_complete`` declaration is true of this app.
    """

    def __init__(self, cut: str) -> None:
        self.cut = cut
        self.records: list[dict[str, Any]] = []
        self.creates = 0
        self.held = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()
        app = self

        # The real API delivery gate needs a readable, alert-free frame.
        from PIL import Image, ImageDraw, ImageFont

        image = Image.new("RGB", (640, 160), "white")
        ImageDraw.Draw(image).text(
            (40, 40), "Record ready", fill="black", font=ImageFont.load_default(size=40)
        )
        frame = io.BytesIO()
        image.save(frame, format="PNG")

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                if self.path == "/screenshot":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(frame.getvalue())
                    return
                with app._lock:
                    self._reply(200, {"records": [dict(r) for r in app.records]})

            def do_POST(self) -> None:  # noqa: N802 - http.server API
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length))
                with app._lock:
                    app.creates += 1
                    hold = app.creates == 1
                    if hold and app.cut == "before_write":
                        record = None
                    else:
                        record = {"id": len(app.records) + 1, **body}
                        app.records.append(record)
                if hold:
                    app.held.set()
                    app.release.wait(CHILD_START_S)
                if record is None:
                    return
                try:
                    self._reply(201, record)
                except OSError:  # the killed child's socket is gone
                    pass

            def _reply(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="sigkill-record-app", daemon=True
        )
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"

    def rows(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self.records]

    def close(self) -> None:
        self.release.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class Deployment:
    """One bundle, its deployment config and the child's environment."""

    def __init__(self, tmp_path: Path, app: RecordApp) -> None:
        from tests.conftest import _isolation_env

        self.root = tmp_path
        self.app = app
        self.bundle = tmp_path / "bundle"
        self.config = tmp_path / "deployment.yaml"
        self.ledger = tmp_path / "ledger" / "idempotency.sqlite"
        effect = Effect(
            kind=EffectKind.RECORD_WRITTEN,
            match=RECORD,
            expected_count=1,
            count_new_only=True,
            risk="irreversible",
            timeout_s=1.0,
        )
        Workflow(
            name="save-triage",
            steps=[
                Step(
                    id="save",
                    intent="save Triage",
                    action=ActionKind.KEY,
                    key="Enter",
                    risk="irreversible",
                    effects=[effect],
                    api_binding=ApiBinding(
                        method="POST",
                        url_template="/api/records",
                        body_template=dict(RECORD),
                        effects=[effect],
                        on_unavailable="halt",
                    ),
                )
            ],
        ).save(self.bundle)
        # Only the alert check uses the synthetic Windows screenshot endpoint.
        self.config.write_text(
            "policy:\n  policy: permissive\n"
            f"backend:\n  kind: windows\n  agent_url: {app.url}\n"
            f"effects:\n  kind: rest\n  base_url: {app.url}\n"
            "  records_path: /api/db\n  records_key: records\n"
            "  records_complete: true\n"
            f"idempotency:\n  key_env: {KEY_ENV}\n  ledger_path: {self.ledger}\n",
            encoding="utf-8",
        )
        package = Path(__file__).resolve().parents[1]
        self.package = package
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
        )
        self.env = env

    def run_argv(self, run_dir: Path) -> list[str]:
        return [
            "run",
            str(self.bundle),
            "--config",
            str(self.config),
            "--run-dir",
            str(run_dir),
            "--durable",
            "--api-base-url",
            self.app.url,
            # Demo admits an unarmed, unsealed synthetic bundle; durability
            # and the idempotency key are what is under test.
            "--profile",
            "demo",
            "--allow-unencrypted",
            "--no-encrypt",
            "--approval-mode",
            "not_gated",
        ]

    def resume_argv(self, run_dir: Path) -> list[str]:
        return [
            "resume",
            str(run_dir),
            "--config",
            str(self.config),
            "--api-base-url",
            self.app.url,
        ]

    def spawn(self, argv: list[str], *, key: str, log: str) -> subprocess.Popen:
        # Files, not pipes: a full pipe could stall the child before its save.
        out = open(self.root / f"{log}.out", "wb")  # noqa: SIM115
        try:
            return subprocess.Popen(
                [sys.executable, "-m", "openadapt_flow", *argv],
                cwd=self.package,
                env={**self.env, KEY_ENV: key},
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        finally:
            out.close()

    def call(self, argv: list[str], *, key: str, log: str) -> tuple[int, str]:
        proc = self.spawn(argv, key=key, log=log)
        try:
            returncode = proc.wait(timeout=180)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        return returncode, self.output(log)

    def output(self, log: str) -> str:
        return (self.root / f"{log}.out").read_text(errors="replace")


@pytest.fixture(params=["after_write", "before_write"])
def deployment(request, tmp_path):
    app = RecordApp(request.param)
    try:
        yield Deployment(tmp_path, app)
    finally:
        app.close()


def _report(run_dir: Path) -> RunReport:
    return RunReport.model_validate_json(sealed_set.read_text(run_dir / "report.json"))


def test_a_sigkilled_run_is_not_saved_again_by_resume_or_a_fresh_run(deployment):
    app = deployment.app
    run_1 = deployment.root / "run-1"
    expected = 1 if app.cut == "after_write" else 0

    child = deployment.spawn(deployment.run_argv(run_1), key="op-1", log="run-1")
    try:
        if not app.held.wait(CHILD_START_S):
            child.kill()
            child.wait()
            pytest.fail(
                "the run never reached the save:\n" + deployment.output("run-1")
            )
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        app.release.set()
    assert child.returncode == -signal.SIGKILL, deployment.output("run-1")[-2000:]
    assert app.creates == 1
    assert len(app.rows()) == expected

    # What the killed run left: the key reserved in the local ledger and the
    # write-ahead pause, both durable before the POST reached the app.
    ledger = IdempotencyLedger(deployment.ledger, namespace=LEDGER_NAMESPACE)
    try:
        assert ledger.lookup("op-1") is not None
    finally:
        ledger.close()
    pending = json.loads((run_1 / "pending_escalation.json").read_text())
    assert pending["category"] == "delivery_uncertain"
    assert pending["delivery_uncertainty"]["operation"] == "first_local_delivery"

    # (a) Resume the killed run: it can't prove the save, so it never resends.
    code, out = deployment.call(
        deployment.resume_argv(run_1), key="op-1", log="resume-1"
    )
    assert code == 3, out[-2000:]
    assert "first_local_delivery_held" in out
    assert app.creates == 1
    assert len(app.rows()) == expected

    # (b) A fresh run of the same bundle under the same key is refused first.
    run_2 = deployment.root / "run-2"
    code, out = deployment.call(deployment.run_argv(run_2), key="op-1", log="run-2")
    assert code != 0, out[-2000:]
    report = _report(run_2)
    assert report.idempotent_replay is True
    assert [r.step_id for r in report.results] == ["<idempotency>"]
    assert app.creates == 1
    assert len(app.rows()) == expected

    # (c) Control: another key saves, so (b) was the ledger's refusal.
    code, out = deployment.call(
        deployment.run_argv(deployment.root / "run-3"), key="op-2", log="run-3"
    )
    assert code == 0, out[-2000:]
    assert app.creates == 2
    assert app.rows()[-1]["patient_id"] == "p1"
    assert len(app.rows()) == expected + 1
