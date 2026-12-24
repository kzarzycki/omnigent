"""Archiving or deleting a claude-cloud session starts the runner that ends its cloud session."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import WrongReplicaError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.transports.ws_tunnel.registry import RunnerIdleShutdownError
from omnigent.server import session_ended
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.helpers import _HostLaunchAttempt
from omnigent.server.routes.sessions import routes_events
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import build_agent_bundle, create_test_session

pytestmark = pytest.mark.asyncio

HOST = uuid.uuid4().hex
CLOUD_ID = "session_01IdleExited9"
CLOUD_EXECUTOR = {"type": "omnigent", "config": {"harness": "acp:claude-cloud"}}


@dataclass
class BridgeHost:
    """A bridge host: it launches runners, each of which hears what the server posts."""

    store: SqlAlchemyConversationStore
    online: bool = True
    connected: set[str] = field(default_factory=set)
    launches: list[str] = field(default_factory=list)
    inits: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    posts: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    stopped: list[tuple[str, str]] = field(default_factory=list)
    on_post: Callable[[], Awaitable[httpx.Response]] | None = None
    refusal: _HostLaunchAttempt | None = None

    @property
    def ended(self) -> list[dict[str, Any]]:
        return [body for _url, body in self.posts if body.get("type") == "session_ended"]

    async def launch(self, conv: Conversation, *_: Any, **__: Any) -> _HostLaunchAttempt:
        if self.refusal is not None:
            return self.refusal
        runner_id = f"runner_new_{len(self.launches)}"
        self.launches.append(conv.id)
        self.store.replace_runner_id(conv.id, runner_id)
        self.connected.add(runner_id)
        return _HostLaunchAttempt(runner_id=runner_id)

    async def client(
        self, session_id: str, *_: Any, conversation: Conversation | None = None, **__: Any
    ) -> BridgeHost | None:
        row = conversation or self.store.get_conversation(session_id)
        return self if row is not None and row.runner_id in self.connected else None

    async def wait_client(self, session_id: str, *_: Any, **__: Any) -> BridgeHost | None:
        return await self.client(session_id)

    async def post(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.posts.append((url, json))
        return await self.on_post() if self.on_post is not None else httpx.Response(204)

    async def delete(self, url: str, *, timeout: float) -> httpx.Response:
        return httpx.Response(204, request=httpx.Request("DELETE", "http://runner"))

    async def initialize(self, session_id: str, *_: Any, **kwargs: Any) -> bool:
        self.inits.append((session_id, kwargs))
        return False

    async def stop(
        self, session_id: str, host_id: str, runner_id: str, *_: Any, **kwargs: Any
    ) -> bool:
        self.stopped.append((runner_id, kwargs["reason"]))
        return True


@pytest.fixture
def host(app: FastAPI, db_uri: str, monkeypatch: pytest.MonkeyPatch) -> BridgeHost:
    """The session's host, with the server's calls to it and to its runners faked."""
    HostStore(db_uri).upsert_on_connect(HOST, "bridge", "owner@example.com")
    host = BridgeHost(SqlAlchemyConversationStore(db_uri))
    connection = SimpleNamespace(owner=None, hello=SimpleNamespace(version="0.0.0"))
    monkeypatch.setattr(
        app.state.host_registry, "get", lambda _id: connection if host.online else None
    )
    monkeypatch.setattr(sessions_facade, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    monkeypatch.setattr(sessions_facade, "_launch_runner_on_host", host.launch)
    monkeypatch.setattr(sessions_facade, "_get_runner_client", host.client)
    monkeypatch.setattr(sessions_facade, "_stop_session_host_runner", host.stop)
    monkeypatch.setattr(orchestration, "_wait_for_host_bound_runner_client", host.wait_client)
    monkeypatch.setattr(orchestration, "_ensure_runner_session_initialized", host.initialize)
    return host


async def idle_session(client: httpx.AsyncClient, host: BridgeHost) -> str:
    """A claude-cloud session, as its agent spec names it, whose runner has left."""
    session = await create_test_session(
        client,
        name="cloud",
        executor=CLOUD_EXECUTOR,
    )
    session_id = str(session["id"])
    host.store.set_host_id(session_id, host_id=HOST, workspace="/tmp/repo")
    host.store.replace_runner_id(session_id, "runner_left")
    host.store.set_session_live_status(session_id, "idle")
    text = f"cloud session: https://claude.ai/code/{CLOUD_ID}\n\ndone"
    host.store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    agent="cloud",
                    content=[{"type": "output_text", "text": text}],
                ),
            )
        ],
    )
    return session_id


async def _drain_stops() -> None:
    await asyncio.gather(*orchestration._detached_stop_tasks, return_exceptions=True)


async def test_archive_starts_the_runner_ends_the_cloud_session_once_and_stops_the_runner(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    archived = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True
    await _drain_stops()

    assert host.launches == [session_id]
    assert host.ended == [
        {"type": "session_ended", "remote_session_id": CLOUD_ID, "require_stop": True}
    ]
    assert [session for session, _ in host.inits] == [session_id]
    assert host.inits[0][1]["suppress_recovery_turn"] is True
    assert host.inits[0][1]["require_success"] is True
    assert host.stopped == [("runner_new_0", "archive")]


async def test_delete_starts_the_runner_ends_the_cloud_session_once_and_stops_the_runner(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    deleted = await client.delete(f"/v1/sessions/{session_id}")
    assert deleted.status_code == 200, deleted.text

    assert host.launches == [session_id]
    assert [notice["remote_session_id"] for notice in host.ended] == [CLOUD_ID]
    assert host.stopped == [("runner_new_0", "delete")]
    assert host.store.get_conversation(session_id) is None


async def test_a_connected_runner_is_told_without_another_and_a_delete_leaves_it_running(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    host.connected.add("runner_left")
    assert (await client.delete(f"/v1/sessions/{session_id}")).status_code == 200
    assert host.launches == [] and len(host.ended) == 1 and host.stopped == []


@pytest.mark.parametrize("method", ["archive", "delete"])
async def test_an_offline_host_fails_the_call_naming_the_cloud_session(
    client: httpx.AsyncClient, host: BridgeHost, method: str
) -> None:
    session_id = await idle_session(client, host)
    host.online = False
    if method == "archive":
        refused = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    else:
        refused = await client.delete(f"/v1/sessions/{session_id}")

    assert refused.status_code == 503, refused.text
    message = refused.json()["error"]["message"]
    assert "bridge runner is offline; the remote session may still be running" in message
    assert CLOUD_ID in message
    assert host.launches == [] and host.ended == []
    row = host.store.get_conversation(session_id)
    assert row is not None and not row.archived


async def test_a_started_runner_that_cannot_end_the_cloud_session_fails_the_archive(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)

    async def refuse() -> httpx.Response:
        return httpx.Response(502, json={"detail": "HTTP 500 from the sessions API"})

    host.on_post = refuse
    refused = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert refused.status_code == 503
    assert CLOUD_ID in refused.text and "HTTP 500" in refused.text
    assert not host.store.get_conversation(session_id).archived


async def test_two_calls_while_the_runner_starts_end_the_cloud_session_once(
    client: httpx.AsyncClient, host: BridgeHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    stops: list[str] = []
    stop = session_ended.stop_remote_session_or_raise

    async def counted(conv: Conversation, **kwargs: Any) -> bool:
        stops.append(conv.id)
        return await stop(conv, **kwargs)

    monkeypatch.setattr(session_ended, "stop_remote_session_or_raise", counted)
    session_id = await idle_session(client, host)
    release = asyncio.Event()

    async def slowly() -> httpx.Response:
        await release.wait()
        return httpx.Response(204)

    host.on_post = slowly
    calls = [
        asyncio.create_task(client.patch(f"/v1/sessions/{session_id}", json={"archived": True}))
        for _ in range(2)
    ]
    await poll_until_async(lambda: host.ended and len(stops) == 2, timeout_s=10, interval_s=0.01)
    release.set()
    assert [response.status_code for response in await asyncio.gather(*calls)] == [200, 200]
    await _drain_stops()
    assert len(host.launches) == 1 and len(host.ended) == 1


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("offline"), RunnerIdleShutdownError("closed idle")]
)
async def test_a_runner_that_leaves_as_the_notice_arrives_is_started_again(
    client: httpx.AsyncClient, host: BridgeHost, error: Exception
) -> None:
    session_id = await idle_session(client, host)
    host.connected.add("runner_left")

    async def leave_once() -> httpx.Response:
        if len(host.ended) == 1:
            host.connected.clear()
            raise error
        return httpx.Response(204)

    host.on_post = leave_once
    archived = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    assert host.launches == [session_id] and len(host.ended) == 2


async def test_a_session_that_archived_itself_is_ended_even_if_its_runner_left_meanwhile(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    archived = await client.patch(
        f"/v1/sessions/{session_id}",
        json={"archived": True},
        headers={ORCHESTRATION_SOURCE_HEADER: session_id},
    )
    assert archived.status_code == 200, archived.text
    await _drain_stops()
    assert host.launches == [session_id] and len(host.ended) == 1
    assert host.stopped == [("runner_new_0", "archive")]


async def test_a_sub_agent_on_its_parents_runner_is_ended_through_the_parents_new_one(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    parent_id = await idle_session(client, host)
    child_id = await idle_session(client, host)
    parent = host.store.get_conversation(parent_id)
    child = host.store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=host.store.get_conversation(child_id).agent_id,
        title="child",
        runner_id=parent.runner_id,
    )
    host.store.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )
    archived = await client.patch(f"/v1/sessions/{child.id}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    await _drain_stops()
    assert host.launches == [parent_id] and len(host.ended) == 1
    assert host.store.get_conversation(child.id).runner_id == "runner_new_0"
    assert host.stopped == [], "the parent's runner stays"


async def test_deleting_a_sub_agent_leaves_the_runner_it_shares_with_its_parent(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    parent_id = await idle_session(client, host)
    child_id = await idle_session(client, host)
    child = host.store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=parent_id,
        agent_id=host.store.get_conversation(child_id).agent_id,
        title="child",
        host_id=HOST,
        workspace="/tmp/repo",
        runner_id="runner_left",
    )
    host.store.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )

    async def parent_joins_the_runner() -> httpx.Response:
        host.store.replace_runner_id(parent_id, "runner_new_0")
        return httpx.Response(204)

    host.on_post = parent_joins_the_runner
    assert (await client.delete(f"/v1/sessions/{child.id}")).status_code == 200
    assert host.launches == [child.id] and len(host.ended) == 1 and host.stopped == []


async def test_a_refused_launch_fails_the_archive_with_the_hosts_reason(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session_id = await idle_session(client, host)
    host.refusal = _HostLaunchAttempt(
        runner_id="runner_refused",
        error_code="harness_not_configured",
        error="harness 'acp' is not configured on host 'bridge'",
    )
    refused = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert refused.status_code == 503
    assert CLOUD_ID in refused.text and "is not configured on host" in refused.text
    assert not host.store.get_conversation(session_id).archived


@pytest.mark.parametrize("connected", [False, True], ids=["no-runner", "left-as-it-was-told"])
async def test_a_call_that_reached_the_wrong_replica_is_sent_on_and_starts_nothing(
    client: httpx.AsyncClient, host: BridgeHost, monkeypatch: pytest.MonkeyPatch, connected: bool
) -> None:
    async def elsewhere(*_: Any, **__: Any) -> None:
        raise WrongReplicaError("the host is on another replica", host_id=HOST)

    async def leave() -> httpx.Response:
        raise httpx.ConnectError("offline")

    session_id = await idle_session(client, host)
    monkeypatch.setattr(routes_events, "_raise_if_runner_on_another_replica", elsewhere)
    host.on_post = leave
    if connected:
        host.connected.add("runner_left")
    refused = await client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert refused.json()["error"]["code"] == "wrong_replica", refused.text
    assert host.launches == []


async def test_a_session_that_never_ran_is_archived_without_starting_a_runner(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session = await create_test_session(client, name="cloud", executor=CLOUD_EXECUTOR)
    host.store.set_host_id(session["id"], host_id=HOST, workspace="/tmp/repo")
    host.store.replace_runner_id(session["id"], "runner_left")
    archived = await client.patch(f"/v1/sessions/{session['id']}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    await _drain_stops()
    assert host.launches == []


@pytest.mark.parametrize(
    ("harness", "fields", "cloud"),
    [
        ("acp", {}, False),
        ("acp", {"sub_agent_name": "cloud"}, True),
        ("acp", {"sub_agent_name": "cloud", "harness_override": "acp"}, False),
        ("claude-native", {"sub_agent_name": "cloud"}, False),
        ("acp:claude-cloud", {"harness_override": "acp:claude-cloud"}, True),
    ],
)
async def test_the_agent_that_runs_the_session_decides_whether_it_is_a_cloud_one(
    client: httpx.AsyncClient,
    host: BridgeHost,
    harness: str,
    fields: dict[str, str],
    cloud: bool,
) -> None:
    other = {"type": "omnigent", "config": {"harness": "acp:other-agent"}}
    bundle = build_agent_bundle(
        "lead", executor=other, sub_agents=[{"name": "cloud", "executor": CLOUD_EXECUTOR}]
    )
    session = await create_test_session(client, name="lead", bundle=bundle)
    conv = replace(host.store.get_conversation(session["id"]), **fields)
    assert session_ended.is_claude_cloud_session(conv, harness) is cloud


async def test_a_session_of_another_acp_agent_is_archived_without_starting_a_runner(
    client: httpx.AsyncClient, host: BridgeHost
) -> None:
    session = await create_test_session(
        client,
        name="other",
        executor={"type": "omnigent", "config": {"harness": "acp:other-agent"}},
    )
    host.store.set_host_id(session["id"], host_id=HOST, workspace="/tmp/repo")
    host.store.replace_runner_id(session["id"], "runner_left")
    archived = await client.patch(f"/v1/sessions/{session['id']}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    await _drain_stops()
    assert host.launches == [] and host.ended == []
