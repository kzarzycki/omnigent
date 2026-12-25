"""What a running ``serve-mcp`` loads: every session keeps one, so its imports are its memory.

Each test launches the command a harness writes into its MCP config, against a
real tool relay, and reads the child's own ``-X importtime`` report.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.claude_native import bridge
from tests._helpers.managed_mcp import expand_entry_value

# Top-level modules ``serve-mcp`` may load on top of a bare interpreter. An addition
# costs memory in every session: measure it before widening this.
_ALLOWED = frozenset(
    """
    __future__ _bisect _blake2 _bz2 _collections _collections_abc _compression _contextvars
    _functools _hashlib _heapq _json _locale _lzma _opcode _operator _queue _random _sha2
    _sha256 _sha512 _socket _sre _stat _struct _typing _weakrefset argparse array bisect
    binascii bz2 collections contextlib contextvars copyreg enum errno fnmatch functools
    gettext grp hashlib heapq http importlib ipaddress itertools json keyword locale lzma
    math omnigent operator posixpath pwd queue random re reprlib runpy select selectors
    shutil signal socket socketserver stat struct tempfile threading token tokenize types
    typing urllib warnings weakref zlib
    """.split()  # noqa: SIM905 - one line per name would bury the list
)

_OMNIGENT = {
    "omnigent",
    "omnigent._env_compat",
    "omnigent.harnesses",
    "omnigent.util",
    "omnigent.util.json_types",
}


def _imports(command: list[str], **kwargs: Any) -> set[str]:
    report = subprocess.run(command, capture_output=True, text=True, check=True, **kwargs).stderr
    return {
        line.rsplit("|", 1)[1].strip()
        for line in report.splitlines()
        if line.startswith("import time:") and not line.endswith("imported package")
    }


def _acp_entry(bridge_dir: Path) -> dict[str, Any]:
    return bridge.build_mcp_config(bridge_dir)["mcpServers"]["omnigent"]


def _claude_sdk_entry(bridge_dir: Path) -> dict[str, Any]:
    """The ``managed-mcp.json`` entry, expanded as Claude Code would for a claude-sdk session."""
    entry: dict[str, Any] = bridge.managed_mcp_relay_entry()
    env = bridge.managed_mcp_relay_env(bridge_dir)
    return {
        "command": expand_entry_value(entry["command"], env),
        "args": [expand_entry_value(arg, env) for arg in entry["args"]],
        "env": {name: expand_entry_value(value, env) for name, value in entry["env"].items()},
    }


def _old_entry(bridge_dir: Path) -> dict[str, Any]:
    """An entry written before ``serve-mcp`` had its own module."""
    entry = _acp_entry(bridge_dir)
    module = "omnigent.harnesses.native_mcp_server"
    entry["args"] = [
        "omnigent.harnesses.claude_native.bridge" if arg == module else arg
        for arg in entry["args"]
    ]
    return entry


@pytest.mark.parametrize(
    ("entry_for", "module", "extra_omnigent"),
    [
        (_acp_entry, "native_mcp_server", set()),
        (_claude_sdk_entry, "native_mcp_server", set()),
        # The dispatch imports the slim module by name, under its harness package.
        (
            _old_entry,
            "claude_native.bridge",
            {"omnigent.harnesses.claude_native", "omnigent.harnesses.native_mcp_server"},
        ),
    ],
    ids=["acp", "claude-sdk", "old-entry"],
)
async def test_serve_mcp_answers_with_an_allow_listed_import_set(
    entry_for: Callable[[Path], dict[str, Any]], module: str, extra_omnigent: set[str]
) -> None:
    bridge_dir = bridge.prepare_acp_mcp_bridge_dir()

    async def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": f"ran {name}"}]}

    relay = bridge.start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "probe"}],
        tool_executor=execute,
        loop=asyncio.get_running_loop(),
    )
    entry = entry_for(bridge_dir)
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "probe"}},
    ]

    def converse() -> tuple[dict[int, Any], str]:
        process = subprocess.Popen(
            [entry["command"], "-X", "importtime", *entry["args"]],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, **entry["env"]},
        )
        assert process.stdin is not None and process.stdout is not None
        process.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
        process.stdin.flush()
        # Read before closing stdin: EOF cancels calls still in flight.
        replies = [json.loads(process.stdout.readline()) for _ in requests]
        _, report = process.communicate(timeout=30)
        return {reply["id"]: reply["result"] for reply in replies}, report

    try:
        results, report = await asyncio.to_thread(converse)
    finally:
        relay.close()

    assert f"omnigent.harnesses.{module}" in entry["args"]
    assert [tool["name"] for tool in results[2]["tools"]] == ["probe"]
    assert "ran probe" in results[3]["content"][0]["text"]
    assert not results[3].get("isError")
    imported = {
        line.rsplit("|", 1)[1].strip()
        for line in report.splitlines()
        if line.startswith("import time:") and not line.endswith("imported package")
    }
    bare = _imports([sys.executable, "-I", "-X", "importtime", "-c", "pass"])
    added = imported - bare
    assert {
        name for name in added if name.split(".")[0] == "omnigent"
    } <= _OMNIGENT | extra_omnigent
    assert {name.split(".")[0] for name in added} - _ALLOWED == set()
    # ``urllib`` and ``http`` are allowed for their small parts only.
    assert not imported & {"urllib.request", "http.client", "http.server", "email", "ssl"}
