"""openadapt-agent is a shim over openadapt_flow.agent: same objects, same command."""

import subprocess
import sys

import openadapt_flow.agent as agent


def test_top_level_is_the_agent_package() -> None:
    import openadapt_agent

    assert openadapt_agent is agent


def test_submodules_are_the_same_objects() -> None:
    from openadapt_agent.cli import main

    import openadapt_flow.agent.cli as new_cli

    assert main is new_cli.main
    assert sys.modules["openadapt_agent.cli"] is new_cli


def test_python_dash_m_still_starts() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "openadapt_agent", "--help"], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert "serve" in result.stdout


def test_console_script_entry_point_resolves() -> None:
    from importlib.metadata import entry_points

    (ep,) = [e for e in entry_points(group="console_scripts") if e.name == "openadapt-agent"]
    assert ep.value == "openadapt_agent.cli:main"
    assert ep.load() is agent.cli.main


# A Flow wheel carries the agent version current when it was built: the PyPI
# openadapt-flow 4.2.0 wheel says 2.2.4. Installed with it, openadapt-agent
# must still report its own release, before and after cli/mcp copy the value.
_STALE_FLOW_WHEEL = """
import contextlib, importlib.metadata, io, json, sys
import openadapt_flow.agent as agent
agent.__version__ = "2.2.4"
if sys.argv[1] == "cli-loaded-first":
    import openadapt_flow.agent.cli, openadapt_flow.agent.mcp
import openadapt_agent
import openadapt_agent.cli as cli
import openadapt_agent.mcp as mcp
out = io.StringIO()
with contextlib.redirect_stdout(out), contextlib.suppress(SystemExit):
    cli.main(["--version"])
print(json.dumps({
    "dist": importlib.metadata.version("openadapt-agent"),
    "shim": openadapt_agent.__version__,
    "flow": agent.__version__,
    "cli": cli.__version__,
    "mcp": mcp.__version__,
    "command": out.getvalue().strip(),
}))
"""


def test_version_comes_from_the_installed_distribution() -> None:
    import json
    from importlib.metadata import version

    expected = version("openadapt-agent")
    assert expected != "2.2.4"
    for order in ("shim-first", "cli-loaded-first"):
        result = subprocess.run(
            [sys.executable, "-c", _STALE_FLOW_WHEEL, order],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        seen = json.loads(result.stdout.strip().splitlines()[-1])
        assert seen.pop("command").endswith(f" {expected}"), order
        assert set(seen.values()) == {expected}, (order, seen)


def test_mcpb_entry_imports_the_shim_before_flow() -> None:
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "openadapt_agent" / "mcpb_entry.py"
    ).read_text(encoding="utf-8")
    assert source.index("import openadapt_agent") < source.index("from openadapt_flow")
