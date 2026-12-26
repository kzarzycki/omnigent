"""Minimal stdio MCP server for testing RunnerMcpManager auto-respawn.

Exposes:
- ``ping``: returns the subprocess PID so callers can verify whether the
  same process handled two calls or a fresh subprocess was spawned.
- ``fail_tool``: raises a tool-level error (``isError=True``) without
  terminating the process.
- ``crash``: exits the process immediately (``os._exit(1)``) to simulate
  an unexpected stdio server death mid-call.
"""

from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("respawn-test")


@mcp.tool()
def ping() -> str:
    """Return the current subprocess PID."""
    return f"pid:{os.getpid()}"


@mcp.tool()
def fail_tool(reason: str = "invalid") -> str:
    """Raise a normal tool-level error without exiting the server."""
    raise ValueError(f"tool failed: {reason}")


@mcp.tool()
def crash() -> str:
    """Terminate the server process immediately to simulate a crash."""
    os._exit(1)


if __name__ == "__main__":
    mcp.run()
