"""Run interop.mjs (the A2A JavaScript SDK) against ``openadapt-agent serve --a2a``.

Prepares a handoff signed by another party, starts the sandbox server trusting
that party's key, and writes ``<date>/evidence.json``. Needs Node 20+ with
``npm ci`` run in this folder, and openadapt-flow with the a2a extra:

    python run_interop.py [--out 2026-11-30]
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HERE = Path(__file__).resolve().parent


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _other_party_handoff(work: Path) -> tuple[dict, dict]:
    """A run receipt and handoff signed by Party A's key, and the registry
    entry the server pins for Party A."""
    from openadapt_types import receipt as r

    from openadapt_flow import handoff as h
    from openadapt_flow.receipt_record import write_receipt_record
    from openadapt_flow.seal_keys import SoftwareSigner

    party = SoftwareSigner(Ed25519PrivateKey.generate(), "generated")
    run = work / "party-a-run"
    run.mkdir()
    report = {
        "workflow_name": "Interop handoff",
        "execution_outcome": "VERIFIED",
        "transaction_outcome": "VERIFIED",
        "success": True,
        "production_eligible": True,
        "started_at": "2026-11-30T12:00:00Z",
        "results": [{"step_id": "s1", "intent": "Open the record", "ok": True}],
    }
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")
    write_receipt_record(run, signer=party, flow_version="interop")
    document = h.make_handoff(
        {"outcome": "done", "ref": "interop-0001"}, h.receipt_for_run(run), signer=party
    )
    registry = {
        "schema": r.REGISTRY_SCHEMA,
        "keys": [{**party.registry_entry(), "role": "customer_key", "org": "Party A"}],
    }
    return document, registry


def _card_key(seal_home: Path) -> dict:
    from openadapt_flow.offline_seal import signer_for

    signer = signer_for(seal_home)
    x = base64.urlsafe_b64encode(signer.public_raw()).rstrip(b"=").decode()
    return {"kid": signer.key_id, "jwk": {"kty": "OKP", "crv": "Ed25519", "x": x}}


def main() -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--out", default=dt.date.today().isoformat())
    args = parser.parse_args()
    node = shutil.which("node")
    if node is None or not (HERE / "node_modules").is_dir():
        print("needs node and `npm ci` in this folder", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        seal_home = work / "seal-home"
        seal_home.mkdir()
        document, registry = _other_party_handoff(work)
        (work / "handoff.json").write_text(json.dumps(document), encoding="utf-8")
        (work / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        env = dict(os.environ, OPENADAPT_SEAL_HOME=str(seal_home))
        (work / "card-key.json").write_text(
            json.dumps(_card_key(seal_home)), encoding="utf-8"
        )
        port = _free_port()
        server = subprocess.Popen(
            [
                shutil.which("openadapt-agent") or "openadapt-agent",
                "serve",
                "--a2a",
                "--a2a-port",
                str(port),
                "--sandbox-engine",
                "simulated",
                "--handoff-keys",
                str(work / "registry.json"),
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        url = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    urllib.request.urlopen(
                        url + "/.well-known/agent-card.json", timeout=2
                    )
                    break
                except OSError:
                    if time.monotonic() > deadline or server.poll() is not None:
                        print(
                            server.stderr.read() if server.stderr else "",
                            file=sys.stderr,
                        )
                        return 1
                    time.sleep(0.3)
            done = subprocess.run(
                [
                    node,
                    str(HERE / "interop.mjs"),
                    url,
                    str(work / "card-key.json"),
                    str(work / "handoff.json"),
                ],
                cwd=HERE,
                capture_output=True,
                text=True,
                timeout=300,
            )
        finally:
            server.terminate()
            server.wait(timeout=10)
        if done.returncode != 0:
            print(done.stderr, file=sys.stderr)
            return done.returncode
        results = json.loads(done.stdout)
    lock = json.loads((HERE / "package-lock.json").read_text(encoding="utf-8"))
    versions = {
        name.split("node_modules/")[-1]: meta["version"]
        for name, meta in lock["packages"].items()
        if name.startswith("node_modules/")
    }
    from openadapt_flow import __version__ as flow_version

    evidence = {
        "date": args.out,
        "server": {
            "command": "openadapt-agent serve --a2a --sandbox-engine simulated --handoff-keys REGISTRY",
            "openadapt_flow": flow_version,
        },
        "client": {
            "node": subprocess.run(
                [node, "--version"], capture_output=True, text=True
            ).stdout.strip(),
            "packages": versions,
        },
        "results": results,
    }
    out = HERE / args.out
    out.mkdir(exist_ok=True)
    (out / "evidence.json").write_text(
        json.dumps(evidence, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(evidence, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
