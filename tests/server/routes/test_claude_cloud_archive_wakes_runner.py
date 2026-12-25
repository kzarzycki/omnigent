"""What the server does for a cloud session's runner that has exited, or is exiting, idle."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.runner.transports.ws_tunnel.transport import RunnerClosedIdleError
from omnigent.server import idle_queue, session_revival
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio

_HOST_ID = "a1b2c3d4e5f61234567890abcdef0123"
_OLD_RUNNER_ID = "b1b2c3d4e5f61234567890abcdef0123"
_NEW_RUNNER_ID = "c1b2c3d4e5f61234567890abcdef0123"
_CLOUD_ID = "session_01ArchiveWake99"
_AGY_ID = "v1/default/jetski_remote_agents_3p_devbox/22222222-3333-4444-5555-666666666666"
_CLOUDS = {
    "acp:claude-cloud": (_CLOUD_ID, f"cloud session: https://claude.ai/code/{_CLOUD_ID}"),
    "acp:agy-cloud": (_AGY_ID, f"cloud session: antigravity-remote://{_AGY_ID}\n\nDone."),
}


@dataclass
class _Host:
    """An exited runner, and the host that can or can't start another."""

    online: bool = True
    # Whether a runner is connected, and how many messages it exits idle on.
    up: bool = False
    closing: int = 0
    launched: list[str] = field(default_factory=list)
    requests: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    stop_runner: AsyncMock = field(default_factory=AsyncMock)


@pytest.fixture
async def host(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Host]:
    state = _Host()

    def runner(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        state.requests.append((request.method, request.url.path, body))
        if state.closing and body.get("type") in ("message", "session_ended"):
            state.closing -= 1
            state.up = False
            raise RunnerClosedIdleError("runner exited idle before taking the request")
        return httpx.Response(204 if request.url.path.endswith("/events") else 200, json={})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner"
    )

    async def bound_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient | None:
        return runner_client if state.up else None

    async def launch(conv: Any, *_args: object) -> SimpleNamespace:
        state.launched.append(conv.id)
        state.up = True
        return SimpleNamespace(error_code=None, error=None, runner_id=_NEW_RUNNER_ID)

    tunnel = SimpleNamespace(owner="local", hello=SimpleNamespace(version="test"))
    monkeypatch.setattr(
        app.state.host_registry, "get", lambda _id: tunnel if state.online else None
    )
    monkeypatch.setattr(sessions_facade, "_get_runner_client", bound_client)
    monkeypatch.setattr(sessions_facade, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0)
    monkeypatch.setattr(sessions_facade, "_HOST_RELAUNCH_RUNNER_CONNECT_TIMEOUT_S", 0.1)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    monkeypatch.setattr(sessions_facade, "_stop_session_host_runner", state.stop_runner)
    monkeypatch.setattr(orchestration, "_launch_runner_on_host", launch)
    monkeypatch.setattr(orchestration, "_wait_for_host_bound_runner_client", bound_client)
    async with runner_client:
        yield state


def _message(role: str, text: str) -> NewConversationItem:
    part = {"type": "input_text" if role == "user" else "output_text", "text": text}
    agent = None if role == "user" else "cloud"
    return NewConversationItem(
        type="message",
        response_id="resp_1",
        data=MessageData(role=role, agent=agent, content=[part]),
    )


async def _exited_cloud_session(
    client: httpx.AsyncClient, db_uri: str, harness: str = "acp:claude-cloud"
) -> str:
    session = await create_test_session(
        client,
        executor={"type": "omnigent", "config": {"harness": harness}},
    )
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(session["id"], _HOST_ID, workspace="/tmp/cloud-ws")
    store.set_runner_id(session["id"], _OLD_RUNNER_ID)
    store.append(session["id"], [_message("assistant", _CLOUDS[harness][1])])
    return session["id"]


async def _end(client: httpx.AsyncClient, session_id: str, action: str) -> httpx.Response:
    if action == "delete":
        return await client.delete(f"/v1/sessions/{session_id}")
    return await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})


@pytest.fixture
def exiting(app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A server that can start runners itself, with no runner stream to subscribe to."""
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())
    session_revival.configure(app, SqlAlchemyConversationStore(db_uri))
    yield
    session_revival.configure(None, None)


@pytest.mark.parametrize("harness", sorted(_CLOUDS))
@pytest.mark.parametrize("action", ["archive", "delete"])
async def test_an_exited_runner_is_started_to_end_the_cloud_session(
    client: httpx.AsyncClient, db_uri: str, host: _Host, action: str, harness: str
) -> None:
    session_id = await _exited_cloud_session(client, db_uri, harness)

    response = await _end(client, session_id, action)

    assert response.status_code == 200, response.text
    assert host.launched == [session_id]
    posted = [(path, body) for method, path, body in host.requests if method == "POST"]
    paths = [path for path, _ in posted]
    ended = f"/v1/sessions/{session_id}/events"
    ends = [body for path, body in posted if path == ended and body["type"] == "session_ended"]
    assert ends == [
        {"type": "session_ended", "remote_session_id": _CLOUDS[harness][0], "require_stop": True}
    ]
    # The new runner learns the session before it is told the end.
    assert paths.index("/v1/sessions") < paths.index(ended)
    # The runner started for this does not stay behind.
    await poll_until_async(lambda: host.stop_runner.await_count, timeout_s=5)


@pytest.mark.parametrize("action", ["archive", "delete"])
async def test_a_runner_closing_idle_is_replaced_to_end_the_cloud_session(
    client: httpx.AsyncClient, db_uri: str, host: _Host, exiting: None, action: str
) -> None:
    session_id = await _exited_cloud_session(client, db_uri)
    host.up, host.closing = True, 1

    response = await _end(client, session_id, action)

    assert response.status_code == 200, response.text
    assert host.launched == [session_id]
    ends = [body for _, _, body in host.requests if body.get("type") == "session_ended"]
    # The exiting runner took nothing; the new one is told.
    assert len(ends) == 2


@pytest.mark.parametrize("harness", sorted(_CLOUDS))
@pytest.mark.parametrize("action", ["archive", "delete"])
async def test_an_offline_host_fails_naming_the_cloud_session(
    client: httpx.AsyncClient, db_uri: str, host: _Host, action: str, harness: str
) -> None:
    host.online = False
    session_id = await _exited_cloud_session(client, db_uri, harness)

    response = await _end(client, session_id, action)

    assert response.status_code == 503, response.text
    message = response.json()["error"]["message"]
    assert _CLOUDS[harness][0] in message and "bridge runner is offline" in message
    assert ("claude.ai" in message) == (harness == "acp:claude-cloud")
    assert host.launched == []
    kept = await client.get(f"/v1/sessions/{session_id}")
    assert kept.status_code == 200 and kept.json()["archived"] is False


async def test_a_quoted_agy_marker_never_names_a_conversation_to_delete(
    client: httpx.AsyncClient, db_uri: str, host: _Host
) -> None:
    """Deleting is irreversible, so only the bridge's own announcement names a conversation."""
    session_id = await _exited_cloud_session(client, db_uri, "acp:agy-cloud")
    other = "cloud session: antigravity-remote://v1/default/x/someone-elses"
    SqlAlchemyConversationStore(db_uri).append(
        session_id,
        [_message("user", other), _message("assistant", f"The brief says: {other}")],
    )

    response = await _end(client, session_id, "archive")

    assert response.status_code == 200, response.text
    named = [b["remote_session_id"] for _, _, b in host.requests if "remote_session_id" in b]
    assert named == [_AGY_ID]


async def test_deleting_a_sub_agent_leaves_the_runner_it_shares_running(
    client: httpx.AsyncClient, db_uri: str, host: _Host
) -> None:
    parent_id = await _exited_cloud_session(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.get_conversation(parent_id)
    assert parent is not None
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=parent.agent_id,
        runner_id=_OLD_RUNNER_ID,
        host_id=_HOST_ID,
        workspace="/tmp/cloud-ws",
    )
    host.up = True  # the shared runner

    response = await client.delete(f"/v1/sessions/{child.id}")

    assert response.status_code == 200, response.text
    assert store.get_conversation(child.id) is None
    # The end is told on the shared runner, which is not stopped under the parent.
    assert any(body.get("type") == "session_ended" for _, _, body in host.requests)
    host.stop_runner.assert_not_awaited()


def _messages(host: _Host) -> list[str]:
    """The text of every message forwarded to a runner, taken or refused."""
    return [
        body["content"][0]["text"]
        for _, path, body in host.requests
        if path.endswith("/events") and body.get("type") == "message"
    ]


@pytest.mark.parametrize("sender", ["person", "server notice", "held message"])
async def test_a_message_an_exiting_runner_never_took_is_sent_once_to_a_new_one(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    host: _Host,
    exiting: None,
    sender: str,
) -> None:
    session_id = await _exited_cloud_session(client, db_uri)
    host.up, host.closing = True, 1

    if sender == "person":
        content = [{"type": "input_text", "text": "still there?"}]
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": content}},
        )
        assert response.status_code == 202, response.text
    elif sender == "server notice":
        await app.state.post_server_message(session_id, None, "still there?")
    else:
        # Claimed by the queue before it is forwarded, so the queue never resends it.
        store = SqlAlchemyConversationStore(db_uri)
        event = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "still there?"}]},
            delivery="queue_on_idle",
        )
        await idle_queue.enqueue(store, session_id, event, user_id=None, headers=Headers({}))
        conv = store.get_conversation(session_id)
        assert conv is not None
        idle_queue.notify_reconnected([conv])
        await poll_until_async(lambda: len(_messages(host)) >= 2, timeout_s=10)
        await poll_until_async(lambda: not session_revival.is_resending(session_id), timeout_s=10)

    # The refused send, then the one the new runner took.
    assert _messages(host) == ["still there?", "still there?"]
    assert host.launched == [session_id]
    # The new runner must not also run the saved message as a recovery turn.
    [init] = [body for _, path, body in host.requests if path == "/v1/sessions"]
    assert '"suppress_recovery_turn": true' in json.dumps(init)
    items = (await client.get(f"/v1/sessions/{session_id}/items")).json()["data"]
    assert sum("still there?" in json.dumps(item) for item in items) == 1
    assert not session_revival.is_resending(session_id)


async def test_a_message_is_sent_again_only_once(
    client: httpx.AsyncClient, db_uri: str, host: _Host, exiting: None
) -> None:
    session_id = await _exited_cloud_session(client, db_uri)
    host.up, host.closing = True, 3

    content = [{"type": "input_text", "text": "still there?"}]
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": content}},
    )

    assert response.status_code == 503, response.text
    assert _messages(host) == ["still there?", "still there?"]
    assert len(host.launched) == 1
    assert not session_revival.is_resending(session_id)


async def test_a_runner_connect_init_during_a_resend_starts_no_recovery_turn(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, host: _Host, exiting: None
) -> None:
    session_id = await _exited_cloud_session(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.get_conversation(session_id)
    assert conv is not None
    inits: list[str] = []

    def connected(request: httpx.Request) -> httpx.Response:
        inits.append(request.content.decode())
        return httpx.Response(201, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(connected), base_url="http://runner"
    ) as new_runner:
        async with session_revival.relaunched_after_idle_exit(conv, store) as woken:
            assert woken is not None
            # The connect hook's init, which carries no suppress flag of its own.
            await app.state.runner_session_initializer.initialize(
                replace(conv, runner_id="d1b2c3d4e5f61234567890abcdef0123"),
                new_runner,
                timeout=5,
            )

    assert '"suppress_recovery_turn": true' in json.dumps(json.loads(inits[0]))
