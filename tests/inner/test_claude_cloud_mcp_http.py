"""The cloud bridge calls Omnigent's tool relay over HTTP, with no ``serve-mcp`` child."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from omnigent.harnesses.claude_native import bridge as native_bridge
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor

_BRIDGE_PATH = Path(__file__).parents[2] / "integrations/claude-cloud-acp/claude_cloud_acp.py"
_TOOLS = [
    {"name": name, "description": name, "parameters": {"type": "object", "properties": {}}}
    for name in ("sys_agent_list", "sys_os_shell")
]


@pytest.fixture
def cloud(tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("claude_cloud_acp_mcp_under_test", _BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE_FILE = tmp_path / "state.json"
    return module


@pytest.fixture
def calls() -> list[str]:
    return []


@pytest.fixture
def relay(calls: list[str]) -> Iterator[tuple[dict, dict]]:
    """A real relay on its own event loop; yields its HTTP and stdio MCP entries."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()

    async def execute(name: str, arguments: dict) -> dict:
        calls.append(name)
        return {"content": [{"type": "text", "text": json.dumps(arguments)}]}

    mcp = OmnigentAcpMcp("test")
    arguments = {"tools": _TOOLS, "tool_executor": execute, "loop": loop}
    try:
        (stdio,) = mcp.session_new_servers(**arguments)
        (http,) = mcp.session_new_servers(**arguments, over_http=True)
        yield http, stdio
    finally:
        mcp.close()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)
        loop.close()


def _request(method: str, mid: int = 1, **params: object) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "method": method, "params": params}


def test_http_entry_answers_as_serve_mcp_does_without_a_child(
    cloud: ModuleType, relay: tuple[dict, dict], calls: list[str]
) -> None:
    http, stdio = relay
    assert http["type"] == "http"
    assert http["url"].endswith("/mcp")
    proxy = cloud.McpProxy(http)
    bridge_dir = Path(stdio["args"][-1])

    started = proxy.handle(_request("initialize"))
    listed = proxy.handle(_request("tools/list", 2))
    called = proxy.handle(_request("tools/call", 3, name="sys_agent_list", arguments={"a": 1}))
    notified = proxy.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})

    assert proxy.proc is None
    assert started["result"] == native_bridge._handle_mcp_request("initialize", {}, bridge_dir)
    served = native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)["tools"]
    assert listed["result"]["tools"] == [t for t in served if t["name"] == "sys_agent_list"]
    stdio_call = native_bridge._call_mcp_tool(
        {"name": "sys_agent_list", "arguments": {"a": 1}}, bridge_dir
    )
    assert called == {"jsonrpc": "2.0", "id": 3, "result": stdio_call}
    assert notified == {"jsonrpc": "2.0", "result": {}}
    assert calls == ["sys_agent_list", "sys_agent_list"]


def test_unknown_and_hidden_tools_are_refused_over_http(
    cloud: ModuleType, relay: tuple[dict, dict], calls: list[str]
) -> None:
    proxy = cloud.McpProxy(relay[0])

    hidden = proxy.handle(_request("tools/call", name="sys_os_shell", arguments={}))
    unknown = proxy.handle(_request("tools/call", 2, name="nope", arguments={}))

    assert "not available" in hidden["error"]["message"]
    assert unknown["result"]["isError"] is True
    assert calls == []


def test_a_repeated_tool_call_runs_once(
    cloud: ModuleType, relay: tuple[dict, dict], calls: list[str]
) -> None:
    proxy = cloud.McpProxy(relay[0])
    message = _request("tools/call", name="sys_agent_list", arguments={})

    first = cloud.once("request-1", message, proxy.handle)
    again = cloud.once("request-1", message, proxy.handle)

    assert again == first
    assert calls == ["sys_agent_list"]


def test_a_relay_that_is_gone_reports_an_unknown_outcome(
    cloud: ModuleType, relay: tuple[dict, dict]
) -> None:
    gone = {**relay[0], "url": "http://127.0.0.1:9/mcp"}
    proxy = cloud.McpProxy(gone)

    reply = proxy.handle(_request("tools/call", name="sys_agent_list", arguments={}))

    assert "outcome is unknown" in reply["error"]["message"]


@pytest.mark.parametrize("declared", [True, False])
@pytest.mark.asyncio
async def test_acp_session_new_asks_for_http_only_when_the_agent_declares_it(
    declared: bool,
) -> None:
    ex = AcpExecutor(AcpAgentConfig(command="x"))
    ex._tool_executor = lambda n, a: None  # type: ignore[assignment]
    ex._omnigent_tools = [{"name": "sys_agent_list"}]
    asked: list[bool] = []
    ex._mcp.session_new_servers = lambda **kw: asked.append(kw["over_http"]) or []  # type: ignore[method-assign]
    capabilities = {"omnigentMcpOverHttp": True} if declared else {}

    async def fake_rpc(method, params, timeout=30.0):
        if method == "initialize":
            return {"result": {"agentCapabilities": capabilities}}
        return {"result": {"sessionId": "s1"}}

    ex._rpc = fake_rpc  # type: ignore[assignment]
    await ex._ensure_initialized()
    await ex._ensure_session()
    assert asked == [declared]
