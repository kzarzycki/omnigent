"""A warm native turn asks the runner only to take the message; any doubt probes again."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.policies import function as function_policies
from omnigent.runtime import pending_inputs
from omnigent.runtime.policies import builder
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions import common, orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.spans import install_span_exporter, spans_named
from tests.server.helpers import create_test_agent

_RUNNER_ID = "runner_warm_turn"
_WRAPPERS = {
    "claude-native": "claude-code-native-ui",
    "antigravity-native": "antigravity-native-ui",
    "codex-native": "codex-native-ui",
}


class _RunnerStream(httpx.AsyncByteStream):
    """The runner's session stream: a ready heartbeat, then whatever the test sends."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.frames.put_nowait({"type": "session.heartbeat"})

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while (frame := await self.frames.get()) is not None:
            yield f"data: {json.dumps(frame)}\n\n".encode()


@dataclass
class _Runner:
    """A runner that answers every request and records the ones a message costs."""

    ensures: int = 0
    messages: int = 0
    streams: list[_RunnerStream] = field(default_factory=list)
    offline_sends: int = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/stream"):
            self.streams.append(_RunnerStream())
            return httpx.Response(200, stream=self.streams[-1])
        if request.method == "POST" and request.url.path.endswith("/resources/terminals"):
            self.ensures += 1
        elif json.loads(request.content or b"{}").get("type") == "message":
            if self.offline_sends:
                self.offline_sends -= 1
                raise httpx.ConnectError("runner offline", request=request)
            self.messages += 1
            return httpx.Response(202, json={})
        return httpx.Response(200, json={})


@dataclass
class _Session:
    client: httpx.AsyncClient
    session_id: str
    runner: _Runner

    async def send(self, text: str = "hello") -> httpx.Response:
        response = await self.client.post(
            f"/v1/sessions/{self.session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            },
        )
        for pending in pending_inputs.snapshot_for(self.session_id):
            pending_inputs.resolve(self.session_id, pending["pending_id"])
        return response

    @property
    def relay(self) -> Any:
        return common._runner_relay_tasks.get(self.session_id)


@pytest.fixture()
def app(policy_app: FastAPI) -> FastAPI:
    """Policy-enabled app for the shared server client fixture."""
    return policy_app


@pytest_asyncio.fixture()
async def start(
    policy_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Callable[[str], Any]]:
    """Create a native session bound to a recording runner."""
    pending_inputs.reset_for_tests()
    runner = _Runner()
    sessions: list[_Session] = []
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner.handle), base_url="http://runner"
    ) as runner_client:
        resolve = AsyncMock(return_value=runner_client)
        monkeypatch.setattr(sessions_routes, "_get_runner_client", resolve)
        monkeypatch.setattr(orchestration, "_get_runner_client", resolve)
        monkeypatch.setattr(orchestration, "_RELAY_RETRY_INTERVAL_S", 0.0)

        async def _start(harness: str) -> _Session:
            agent = await create_test_agent(
                policy_client,
                name=_WRAPPERS[harness],
                executor={"type": "omnigent", "config": {"harness": harness}},
            )
            created = await policy_client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent["id"],
                    "labels": {"omnigent.ui": "terminal", "omnigent.wrapper": _WRAPPERS[harness]},
                },
            )
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            assert SqlAlchemyConversationStore(db_uri).set_runner_id(session_id, _RUNNER_ID)
            sessions.append(_Session(policy_client, session_id, runner))
            return sessions[-1]

        yield _start
        for session in sessions:
            if (relay := session.relay) is not None:
                relay.task.cancel()
                await asyncio.gather(relay.task, return_exceptions=True)


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0)


@pytest.mark.parametrize("harness", ["claude-native", "antigravity-native"])
async def test_warm_turns_repeat_no_init_and_no_policy_compile(
    start: Callable[[str], Any], monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    """After the first turn, a message costs the runner one request: the message."""
    compiled = 0
    compile_policy = function_policies.compile_function_policy

    def _count(*args: Any, **kwargs: Any) -> Any:
        nonlocal compiled
        compiled += 1
        return compile_policy(*args, **kwargs)

    monkeypatch.setattr(builder, "compile_function_policy", _count)
    session = await start(harness)
    assert (await session.send()).status_code == 202
    assert (session.runner.ensures, session.runner.messages) == (1, 1)

    exporter = install_span_exporter(monkeypatch)
    compiled = 0
    for turn in range(3):
        assert (await session.send(f"turn {turn}")).status_code == 202

    assert (session.runner.ensures, session.runner.messages) == (1, 4)
    assert len(session.runner.streams) == 1
    assert compiled == 0
    assert len(spans_named(exporter, "api.message_post")) == 3
    assert len(spans_named(exporter, "api.input_policy")) == 3
    assert spans_named(exporter, "api.terminal_init") == []
    assert spans_named(exporter, "api.relay_init") == []


async def test_codex_probes_every_turn(start: Callable[[str], Any]) -> None:
    """Codex's probe answers with its policy notice, so no turn may skip it."""
    session = await start("codex-native")
    await session.send()
    await session.send()
    assert (session.runner.ensures, session.runner.messages) == (2, 2)


async def test_a_policy_added_between_warm_turns_blocks_the_next_one(
    start: Callable[[str], Any],
) -> None:
    session = await start("claude-native")
    await session.send()
    await session.send()
    added = await session.client.post(
        f"/v1/sessions/{session.session_id}/policies",
        json={
            "name": "deny_input",
            "type": "python",
            "handler": "omnigent.policies.builtins.cel.cel_policy",
            "factory_params": {
                "expression": 'event.type == "request" ? {"result": "DENY"} : {"result": "ALLOW"}'
            },
        },
    )
    assert added.status_code in (200, 201), added.text
    denied = await session.send("blocked")
    assert denied.json().get("denied") is True
    assert session.runner.messages == 2


@pytest.mark.parametrize("doubt", ["closed", "stream_lost", "stream_quiet", "rebound"])
async def test_doubt_about_the_terminal_probes_again(
    start: Callable[[str], Any], doubt: str
) -> None:
    """A closed pane, a lost or silent stream, or another runner withdraws the shortcut."""
    session = await start("claude-native")
    await session.send()
    relay = session.relay
    assert relay.native_terminal == "claude-native"
    if doubt == "closed":
        session.runner.streams[0].frames.put_nowait(
            {
                "type": "session.resource.deleted",
                "resource_id": "terminal_claude_main",
                "resource_type": "terminal",
            }
        )
        await _until(lambda: relay.native_terminal is None)
    elif doubt == "stream_lost":
        session.runner.streams[0].frames.put_nowait(None)
        await _until(lambda: len(session.runner.streams) == 2)
    elif doubt == "stream_quiet":
        relay.last_frame_at -= common._NATIVE_TERMINAL_STREAM_FRESH_S
    else:
        relay.runner_id = "runner_replaced"

    await session.send()
    assert (session.runner.ensures, session.runner.messages) == (2, 2)


async def test_a_close_during_the_probe_is_not_overwritten(start: Callable[[str], Any]) -> None:
    session = await start("claude-native")
    await session.send()
    epoch = common._native_terminal_epoch(session.session_id)
    common._forget_native_terminal(session.session_id)
    common._confirm_native_terminal(
        session.session_id, runner_id=_RUNNER_ID, harness="claude-native", epoch=epoch
    )
    assert session.relay.native_terminal is None


async def test_an_offline_runner_on_a_warm_turn_gets_the_probe_then_one_message(
    start: Callable[[str], Any],
) -> None:
    """The unsent message falls back to the probe, which waits for a reconnect."""
    session = await start("claude-native")
    await session.send()
    session.runner.offline_sends = 1
    assert (await session.send()).status_code == 202
    assert (session.runner.ensures, session.runner.messages) == (2, 2)
