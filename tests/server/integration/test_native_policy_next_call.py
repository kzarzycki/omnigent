"""A policy change reaches the very next native tool call, in every native harness.

Each case runs the hook command the harness really installs, over the real tool relay,
against a real server and a real runner app. Nothing on the way from the policy write to
the hook's cached ALLOW is faked, so a break in any layer fails here.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.codex_native import app_server as codex_app_server
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.runtime import _globals
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.builder import invalidate_default_policy_specs_cache
from omnigent.server.routes import session_policies
from omnigent.server.routes import sessions as sessions_routes
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.runner.conftest import _build_app_for_spec, _runner_client
from tests.runner.native_helpers import _harness_spec
from tests.server.helpers import create_test_agent

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(sys.platform == "win32", reason="the hook guards are POSIX shell"),
]

# Kept before the `start` fixture stops the runner from starting relays of its own.
_START_RELAY = claude_bridge.start_tool_relay
_HARNESSES = ["claude-native", "antigravity-native", "codex-native"]
_TOOL = "Bash"
_DENY_TOOL = {
    "name": "deny_tool",
    "type": "python",
    "handler": "omnigent.policies.builtins.safety.deny_tools",
    "factory_params": {"blocked": [_TOOL]},
}
_BUDGET = {
    "name": "budget",
    "type": "python",
    "handler": "omnigent.policies.builtins.cost.cost_budget",
    "factory_params": {"max_cost_usd": 1.0},
}


def _claude_command(root: Path, session_id: str) -> tuple[Path, str]:
    bridge_dir = claude_bridge.prepare_bridge_dir(session_id, workspace=root)
    settings = claude_bridge.build_hook_settings(bridge_dir, ap_server_url="http://127.0.0.1:9")
    return bridge_dir, settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]


def _codex_command(root: Path, session_id: str) -> tuple[Path, str]:
    bridge_dir = codex_bridge.bridge_dir_for_bridge_id(session_id)
    codex_bridge.write_bridge_state(
        bridge_dir,
        codex_bridge.CodexNativeBridgeState(
            session_id=session_id,
            socket_path="ws://127.0.0.1:9",
            thread_id="thread_1",
            codex_home=str(root / "codex-home"),
        ),
    )
    return bridge_dir, codex_app_server._codex_policy_hook_command(bridge_dir, None)


def _agy_command(root: Path, session_id: str) -> tuple[Path, str]:
    del root
    bridge_dir = agy_bridge.bridge_dir_for_bridge_id(session_id)
    agy_bridge.write_bridge_state(
        bridge_dir,
        agy_bridge.AntigravityNativeBridgeState(session_id=session_id, conversation_id="agy_1"),
    )
    entry: Any = agy_bridge.build_policy_hook_entry(bridge_dir)
    return bridge_dir, entry["PreToolUse"][0]["hooks"][0]["command"]


_COMMANDS: dict[str, tuple[Any, Callable[[Path, str], tuple[Path, str]]]] = {
    "claude-native": (claude_bridge, _claude_command),
    "codex-native": (codex_bridge, _codex_command),
    "antigravity-native": (agy_bridge, _agy_command),
}


@dataclass
class _NativeSession:
    """A native session's installed hook, and the evaluations that reached the server."""

    harness: str
    session_id: str
    command: str
    asked: list[str] = field(default_factory=list)

    async def call_tool(self) -> str:
        """Run the harness's PreToolUse hook for one tool call; return its decision."""
        payload: dict[str, object] = (
            {"toolCall": {"id": "t1", "name": _TOOL, "args": {}}}
            if self.harness == "antigravity-native"
            else {"hook_event_name": "PreToolUse", "tool_name": _TOOL, "tool_input": {}}
        )
        done = await asyncio.to_thread(
            subprocess.run,
            ["sh", "-c", self.command],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        if self.harness != "antigravity-native" and not done.stdout.strip():
            return "allow"  # Claude and Codex read silence as "no objection".
        answer = json.loads(done.stdout)
        return answer.get("decision") or answer["hookSpecificOutput"]["permissionDecision"]


@pytest.fixture()
def app(policy_app: FastAPI) -> FastAPI:
    """Policy-enabled app for the shared server client fixture."""
    return policy_app


@pytest.fixture(autouse=True)
def _no_wall_clock(policy_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Open the longest window, and fail if a change waits it out instead of closing it."""
    del policy_client  # Its app initialises the runtime these patches replace.

    async def waited(changed_at: float) -> None:
        raise AssertionError("the runner did not confirm it closed the allow window")

    monkeypatch.setattr(
        _globals, "_caps", RuntimeCaps(native_hook_allow_cache_seconds=lambda: 300.0)
    )
    monkeypatch.setattr(session_policies, "_wait_out_allow_windows", waited)
    monkeypatch.setattr(session_policies, "_allow_windows", {})
    monkeypatch.setattr(session_policies, "_STARTED_AT", float("-inf"))
    invalidate_default_policy_specs_cache()


_Start = Callable[..., Awaitable[_NativeSession]]


@pytest_asyncio.fixture()
async def start(
    policy_client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_Start]:
    """Start native sessions on a real runner app, with their relay and installed hook."""
    relays: list[claude_bridge.ClaudeNativeToolRelay] = []
    clients: list[Any] = []
    store = SqlAlchemyConversationStore(db_uri)

    async def no_terminal(*args: Any, **kwargs: Any) -> None:
        """Start no harness CLI: only its hook command is under test."""

    def no_runner_relay(**kwargs: Any) -> None:
        raise RuntimeError("the test starts the relay")

    monkeypatch.setattr("omnigent.runner.app._launch_native_terminal", no_terminal)
    monkeypatch.setattr(claude_bridge, "start_tool_relay", no_runner_relay)

    async def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError(f"unexpected relayed tool call {name}")

    async def start_session(harness: str, session_id: str) -> _NativeSession:
        bridge_module, command_for = _COMMANDS[harness]
        monkeypatch.setattr(bridge_module, "_BRIDGE_ROOT", tmp_path / "bridge")
        runner_app, _ = await _build_app_for_spec(_harness_spec(harness))
        runner_context = _runner_client(runner_app)
        runner = await runner_context.__aenter__()
        clients.append(runner_context)
        created = await runner.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": "0" * 32}
        )
        assert created.status_code == 201, created.text
        store.replace_runner_id(session_id, "runner_1")

        async def get_runner_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            return runner

        monkeypatch.setattr(sessions_routes, "_get_runner_client", get_runner_client)
        bridge_dir, command = command_for(tmp_path, session_id)
        session = _NativeSession(harness, session_id, command)

        async def record(request: httpx.Request) -> None:
            session.asked.append(request.url.path)

        policy_transport = httpx.AsyncClient(
            transport=policy_client._transport,
            base_url=policy_client.base_url,
            headers=policy_client.headers,
            event_hooks={"request": [record]},
        )
        relays.append(
            _START_RELAY(
                bridge_dir=bridge_dir,
                tools=[],
                tool_executor=execute,
                loop=asyncio.get_running_loop(),
                policy_client=policy_transport,
                session_id=session_id,
            )
        )
        return session

    yield start_session
    for relay in relays:
        await asyncio.to_thread(relay.close)
    for context in clients:
        await context.__aexit__(None, None, None)


async def _create_session(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(client)
    response = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.parametrize("harness", _HARNESSES)
@pytest.mark.parametrize("scope", ["session", "default", "parent"])
async def test_policy_added_mid_session_stops_the_next_tool_call(
    policy_client: httpx.AsyncClient,
    db_uri: str,
    start: _Start,
    harness: str,
    scope: str,
) -> None:
    """An open allow window never outlives a policy, wherever that policy was added."""
    owner_id = session_id = await _create_session(policy_client)
    if scope == "parent":
        store = SqlAlchemyConversationStore(db_uri)
        parent = store.get_conversation(owner_id)
        assert parent is not None
        session_id = store.create_conversation(
            agent_id=parent.agent_id, kind="sub_agent", parent_conversation_id=owner_id
        ).id
    session = await start(harness, session_id)

    assert await session.call_tool() == "allow"
    assert len(session.asked) == 1
    assert await session.call_tool() == "allow"
    # The second answer came from the open window, so there is something to go stale.
    assert len(session.asked) == 1

    path = "/v1/policies" if scope == "default" else f"/v1/sessions/{owner_id}/policies"
    created = await policy_client.post(path, json=_DENY_TOOL)
    assert created.status_code < 300, created.text

    assert await session.call_tool() == "deny"
    assert len(session.asked) == 2


@pytest.mark.parametrize("harness", _HARNESSES)
async def test_budget_spent_between_tool_calls_stops_the_next_one(
    policy_client: httpx.AsyncClient, db_uri: str, start: _Start, harness: str
) -> None:
    """A cost policy's ALLOW is never reused: every call reads the spend again."""
    session_id = await _create_session(policy_client)
    created = await policy_client.post(f"/v1/sessions/{session_id}/policies", json=_BUDGET)
    assert created.status_code < 300, created.text
    session = await start(harness, session_id)

    assert [await session.call_tool() for _ in range(2)] == ["allow", "allow"]
    assert len(session.asked) == 2
    SqlAlchemyConversationStore(db_uri).set_session_usage(session_id, {"total_cost_usd": 5.0})

    assert await session.call_tool() == "deny"
