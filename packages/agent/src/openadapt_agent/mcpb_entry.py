"""MCPB launch file (manifest.json `entry_point`). The code is openadapt_flow.agent.mcpb_entry."""

# Import the shim first: it stamps the installed openadapt-agent version onto
# openadapt_flow.agent before cli and mcp copy `__version__`.
import openadapt_agent  # noqa: F401
from openadapt_flow.agent.mcpb_entry import main

if __name__ == "__main__":
    raise SystemExit(main())
