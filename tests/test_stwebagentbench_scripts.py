"""Static checks on the ST-WebAgentBench EC2 scripts: they parse, and keep the resilience settings."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

DIR = Path(__file__).resolve().parents[1] / "benchmarks" / "stwebagentbench"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    "script", ["run_ec2.sh", "instance_user_data.sh", "remote_run.sh"]
)
def test_script_parses(script):
    proc = subprocess.run(
        ["bash", "-n", str(DIR / script)], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr


def test_run_ec2_survives_ssh_drops_and_ip_changes():
    s = (DIR / "run_ec2.sh").read_text()
    assert "ServerAliveInterval=15 -o ServerAliveCountMax=2" in s
    # The harness launch is fully detached, so ssh returns and a drop cannot end the run.
    assert "</dev/null > ~/stweb/remote.log 2>&1 &" in s
    assert '--cidr "$NEW_IP/32"' in s and "0.0.0.0/0" not in s
    assert "--noproxy 127.0.0.1,localhost" in s
    assert (
        "evaluator_backend=" in s
        and "OPENAI_BASE_URL=http://127.0.0.1:${CC_PORT}/v1" in s
    )


def test_instances_drop_dead_ssh_clients():
    s = (DIR / "instance_user_data.sh").read_text()
    assert "ClientAliveInterval 15" in s and "ClientAliveCountMax 2" in s
    assert "systemctl reload ssh" in s
