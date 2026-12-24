"""A message whose runner closed idle as it arrived runs once, on a runner started for it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner.transports.ws_tunnel.registry import RunnerIdleShutdownError
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_events
from omnigent.server.runner_wake import RunnerWaker
from omnigent.server.scheduled import fire
from tests.server.routes.test_claude_cloud_archive_wakes_runner import (
    BridgeHost,
    idle_session,
)
from tests.server.routes.test_claude_cloud_archive_wakes_runner import host as host
from tests.server.scheduled.test_fire import _task

pytestmark = pytest.mark.asyncio

LEFT = [
    pytest.param(httpx.ConnectError("offline"), id="offline-when-sent"),
    pytest.param(RunnerIdleShutdownError("closed idle"), id="closed-with-it-in-flight"),
]


@pytest.fixture(autouse=True)
def _runner_calls(app: FastAPI, host: BridgeHost, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state, "runner_session_initializer", None)

    async def ready(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(orchestration, "_ensure_runner_relay_ready", ready)
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", ready)
    for module in (routes_events, sessions_facade):
        monkeypatch.setattr(module, "_ensure_runner_session_initialized", host.initialize)


def _leaves_on_the_first_message(host: BridgeHost, error: Exception) -> None:
    """The connected runner drops the first message it is sent, then is gone."""
    host.connected.add("runner_left")

    async def respond() -> httpx.Response:
        url, body = host.posts[-1]
        if url.endswith("/skills/resolve"):
            return httpx.Response(200, json={"meta_text": "<skill>do it</skill>"})
        if body.get("type") == "message" and "runner_left" in host.connected:
            host.connected.discard("runner_left")
            raise error
        return httpx.Response(202)

    host.on_post = respond


def _messages(host: BridgeHost) -> list[dict[str, Any]]:
    return [body for _url, body in host.posts if body.get("type") == "message"]


def _message(text: str = "are you there") -> dict[str, Any]:
    return {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }


def _stored_users(host: BridgeHost, session_id: str) -> int:
    items = host.store.list_items(session_id, limit=50, order="asc").data
    return sum(getattr(item.data, "role", None) == "user" for item in items)


@pytest.mark.parametrize("error", LEFT)
async def test_the_message_is_stored_once_and_runs_on_a_new_runner(
    client: httpx.AsyncClient, host: BridgeHost, error: Exception
) -> None:
    session_id = await idle_session(client, host)
    _leaves_on_the_first_message(host, error)

    sent = await client.post(f"/v1/sessions/{session_id}/events", json=_message())
    assert sent.status_code == 202, sent.text
    first, second = _messages(host)
    assert first == second and first["persisted_item_id"] == sent.json()["item_id"]
    assert host.launches == [session_id]
    assert host.inits[-1][1]["suppress_recovery_turn"] is True
    assert _stored_users(host, session_id) == 1


async def test_a_skill_command_is_sent_again_too(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    _leaves_on_the_first_message(host, RunnerIdleShutdownError("closed idle"))
    sent = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "slash_command", "data": {"kind": "skill", "name": "review"}},
    )
    assert sent.status_code == 202, sent.text
    first, second = _messages(host)
    assert first == second and host.launches == [session_id]


async def test_a_message_the_runner_may_have_run_is_not_sent_again(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    _leaves_on_the_first_message(host, ConnectionError("tunnel closed"))
    sent = await client.post(f"/v1/sessions/{session_id}/events", json=_message())
    assert sent.status_code == 503
    assert len(_messages(host)) == 1 and host.launches == []


@pytest.mark.parametrize("cause", ["host offline", "launch refused"])
async def test_a_message_that_cannot_be_sent_again_still_fails_the_call(
    client: httpx.AsyncClient, host: BridgeHost, cause: str
) -> None:
    session_id = await idle_session(client, host)
    _leaves_on_the_first_message(host, RunnerIdleShutdownError("closed idle"))
    host.online = cause != "host offline"
    host.refusal = _HostLaunchAttempt(
        runner_id="runner_refused", error_code="harness_not_configured", error="no harness"
    )
    sent = await client.post(f"/v1/sessions/{session_id}/events", json=_message())
    assert sent.status_code == 503
    assert "persisted but could not be delivered" in sent.text
    assert len(_messages(host)) == 1


async def test_a_reminder_is_sent_again_too(
    app: FastAPI, client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    _leaves_on_the_first_message(host, RunnerIdleShutdownError("closed idle"))
    deps = SimpleNamespace(
        app_state=app.state,
        conversation_store=host.store,
        agent_store=app.state.agent_store,
        runner_router=None,
        file_store=None,
        artifact_store=None,
    )
    task = _task(kind="reminder", prompt="check the build", user_id=None)
    dispatch = fire._make_reuse_dispatch(deps)  # type: ignore[arg-type]
    await dispatch(host.store.get_conversation(session_id), task)
    first, second = _messages(host)
    assert first == second and "check the build" in str(second)


async def test_a_message_to_a_sub_agent_starts_the_runner_it_shares_with_its_parent(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    parent_id = await idle_session(client, host)
    parent = host.store.get_conversation(parent_id)
    middle = host.store.create_conversation(
        kind="sub_agent", parent_conversation_id=parent_id, title="m", runner_id="runner_left"
    )
    child = host.store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=middle.id,
        agent_id=parent.agent_id,
        title="child",
        runner_id="runner_left",
    )
    sent = await client.post(f"/v1/sessions/{child.id}/events", json=_message())
    assert sent.status_code == 202, sent.text
    assert host.launches == [parent_id]
    assert host.inits[-1][0] == child.id
    assert host.store.get_conversation(child.id).runner_id == "runner_new_0"


@pytest.mark.parametrize(("recovery", "sends"), [("history_resume", 1), ("none", 2)])
async def test_a_message_the_new_runner_already_resumed_is_not_sent_to_it(
    monkeypatch: pytest.MonkeyPatch, recovery: str, sends: int
) -> None:
    """The connect hook may initialize the session first, and its init runs the message."""

    async def initialize(*_: Any, **__: Any) -> httpx.Response:
        return httpx.Response(201, json={"recovery_turn": recovery})

    async def wake(self: RunnerWaker, conv: Any) -> tuple[Any, Any]:
        return "new runner", conv

    monkeypatch.setattr(RunnerWaker, "wake", wake)
    state = SimpleNamespace(runner_session_initializer=SimpleNamespace(initialize=initialize))
    clients: list[Any] = []

    async def send(client: Any) -> httpx.Response:
        clients.append(client)
        if len(clients) == 1:
            raise RunnerIdleShutdownError("closed idle")
        return httpx.Response(202)

    waker = RunnerWaker(state, None, None)  # type: ignore[arg-type]
    response = await waker.send_message(SimpleNamespace(id="s"), "old runner", send)  # type: ignore[arg-type]
    assert response.status_code == 202
    assert clients == ["old runner", "new runner"][:sends]
