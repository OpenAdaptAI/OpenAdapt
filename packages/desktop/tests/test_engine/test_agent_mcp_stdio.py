"""The agent's MCP server, started the documented way and asked over stdio.

A process with no Desktop to talk to still has to start and list its tools,
because that is what an agent does first. ``mcp`` is in the ``dev`` extra, so a
missing package fails here instead of skipping.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from openadapt_desktop import agent_mcp

ROOT = Path(__file__).resolve().parents[2]
TOOL_NAMES = {
    "list_workflows",
    "get_check_setup",
    "answer_record_check",
    "answer_values",
    "run_checks",
    "invoke_workflow",
    "propose_voice_command",
}


#: A real MCP client in its own process, because the client forks to start the
#: server and this suite never forks pytest (see ``tests/conftest.py``).
CLIENT = """
import asyncio, json, os, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def talk():
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "openadapt_desktop.agent_mcp"],
        env=dict(os.environ),
    )
    async with stdio_client(server) as (read, write):
        async with ClientSession(read, write) as session:
            started = await session.initialize()
            listed = await session.list_tools()
            asked = await session.call_tool(
                "invoke_workflow",
                {"workflow_id": "wf-1", "params": {}, "authority": "read_only"},
            )
            return {
                "name": started.serverInfo.name,
                "instructions": started.instructions,
                "tools": {tool.name: tool.inputSchema for tool in listed.tools},
                "answer": json.loads(asked.content[0].text),
            }

print(json.dumps(asyncio.run(asyncio.wait_for(talk(), 60))))
"""


def test_the_server_starts_over_stdio_and_lists_every_tool(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-c", CLIENT],
        env={**os.environ, agent_mcp.DISCOVERY_ENV: str(tmp_path / "not-running.json")},
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    talked = json.loads(result.stdout)
    assert talked["name"] == agent_mcp.SERVER_NAME
    assert "never say it ran" in " ".join(talked["instructions"].split())
    assert set(talked["tools"]) == TOOL_NAMES
    tools = talked["tools"]
    assert tools["invoke_workflow"]["required"] == ["workflow_id", "params", "authority"]
    assert tools["propose_voice_command"]["required"] == ["transcript"]
    # With Desktop closed the tool says so in words, and the server stays up.
    assert talked["answer"]["ok"] is False and "isn't running" in talked["answer"]["error"]


def test_without_the_package_it_names_the_install_command(tmp_path: Path) -> None:
    (tmp_path / "mcp.py").write_text("raise ModuleNotFoundError('no mcp', name='mcp')\n")
    result = subprocess.run(
        [sys.executable, "-m", "openadapt_desktop.agent_mcp"],
        env={**os.environ, "PYTHONPATH": os.pathsep.join([str(tmp_path), str(ROOT)])},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1 and result.stdout == ""
    assert 'pip install "openadapt-desktop[agent]"' in result.stderr
    assert "Traceback" not in result.stderr


def test_the_documented_install_is_the_declared_and_locked_one() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    extras = project["optional-dependencies"]
    assert any(re.match(r"mcp\b", requirement) for requirement in extras["agent"])
    assert "openadapt-desktop[agent]" in extras["dev"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text("utf-8"))
    assert "mcp" in {package["name"] for package in lock["package"]}
    docs = (ROOT / "docs" / "SETUP_INPUTS.md").read_text("utf-8")
    assert 'python -m pip install "openadapt-desktop[agent]"' in docs
    assert "python -m openadapt_desktop.agent_mcp" in docs
    assert set(agent_mcp.TOOLS) == TOOL_NAMES and all(f"`{name}`" in docs for name in TOOL_NAMES)
