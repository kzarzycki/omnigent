"""Stopping, tripping or relaunching one session of a shared runner spares the others."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.host.frames import HostHelloFrame, decode_host_frame
from omnigent.runner.identity import token_bound_runner_id
from omnigent.server import session_live_state, session_revival, shared_runners
from omnigent.server.circuit_breaker import ServerBreakerActions
from omnigent.server.routes import sessions
from omnigent.server.routes._sessions import helpers, orchestration
from omnigent.server.shared_runners import SHARED_RUNNER_LABEL_KEY, SharedRunners
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_HOST = "b" * 32
_RUNNER = "runner-shared"


@pytest.fixture
def pair(db_uri: str) -> tuple[SqlAlchemyConversationStore, str, str]:
    """Two top-level sessions on one shared runner."""
    store = SqlAlchemyConversationStore(db_uri)
    ids = []
    for _ in range(2):
        conv = store.create_conversation(host_id=_HOST, workspace="/work")
        store.set_runner_id(conv.id, _RUNNER)
        store.set_labels(conv.id, {SHARED_RUNNER_LABEL_KEY: f"{_RUNNER}:digest"})
        ids.append(conv.id)
    return store, ids[0], ids[1]


def _add_child(store: SqlAlchemyConversationStore, parent: str, status: str) -> str:
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=parent)
    store.set_runner_id(child.id, _RUNNER)
    store.set_session_live_status(child.id, status)
    return child.id


def _released(runner: SimpleNamespace) -> set[str]:
    return {path.split("/")[-1] for method, path in runner.requests if method == "DELETE"}


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The shared runner's requests and the runners the host was asked to stop."""
    seen = SimpleNamespace(requests=[], stopped=[])

    def handle(request: httpx.Request) -> httpx.Response:
        seen.requests.append((request.method, request.url.path))
        return httpx.Response(204)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://runner")
    monkeypatch.setattr(sessions, "_get_runner_client", AsyncMock(return_value=client))

    async def stop(session_id: str, host_id: str, runner_id: str, *_: Any, **__: Any) -> bool:
        seen.stopped.append(runner_id)
        return True

    monkeypatch.setattr(sessions, "_stop_session_host_runner", stop)
    monkeypatch.setattr(helpers, "_stop_session_host_runner", stop)
    return seen


async def test_stop_releases_only_the_stopped_session_until_it_is_the_last(
    client: httpx.AsyncClient,
    pair: tuple[SqlAlchemyConversationStore, str, str],
    runner: SimpleNamespace,
) -> None:
    store, stopped, kept = pair
    stop = {"type": "stop_session", "data": {}}
    response = await client.post(f"/v1/sessions/{stopped}/events", json=stop)
    assert response.status_code == 202, response.text
    assert ("DELETE", f"/v1/sessions/{stopped}") in runner.requests
    assert runner.stopped == []
    labels = store.get_conversation(kept).labels
    assert not session_revival.is_session_intentionally_stopped(kept, _RUNNER, labels=labels)

    response = await client.post(f"/v1/sessions/{kept}/events", json=stop)
    assert response.status_code == 202, response.text
    assert runner.stopped == [_RUNNER]


@pytest.mark.parametrize("ending", ["stop", "delete", "archive", "breaker"])
async def test_ending_a_parent_ends_its_own_sub_agents_and_nobody_else_s(
    client: httpx.AsyncClient,
    pair: tuple[SqlAlchemyConversationStore, str, str],
    runner: SimpleNamespace,
    ending: str,
) -> None:
    store, parent, other = pair
    busy, idle = _add_child(store, parent, "running"), _add_child(store, parent, "idle")
    grandchild = _add_child(store, busy, "running")
    others_child = _add_child(store, other, "running")
    elsewhere = store.create_conversation(kind="sub_agent", parent_conversation_id=parent).id
    store.set_runner_id(elsewhere, "runner-elsewhere")

    if ending == "stop":
        stop = {"type": "stop_session", "data": {}}
        response = await client.post(f"/v1/sessions/{parent}/events", json=stop)
        assert response.status_code == 202, response.text
    elif ending == "delete":
        assert (await client.delete(f"/v1/sessions/{parent}")).status_code == 200
    elif ending == "archive":
        store.update_conversation(parent, archived=True)
        await orchestration._archive_stop(parent, store, object(), None)
    else:
        actions = ServerBreakerActions(
            conversation_store=store, runner_router=object(), host_registry=None
        )
        await actions.hard_stop(parent)

    assert _released(runner) == {parent, busy, idle, grandchild}
    assert runner.stopped == []
    if ending == "stop":
        marked = {
            row.id
            for row in store.list_conversations_by_runner_id(_RUNNER)
            if session_revival.is_session_intentionally_stopped(row.id, labels=row.labels)
        }
        assert marked == {parent, busy, grandchild}
    assert others_child not in _released(runner)


async def test_an_intentional_stop_rechecks_who_uses_the_runner(
    pair: tuple[SqlAlchemyConversationStore, str, str], runner: SimpleNamespace
) -> None:
    store, stopped, kept = pair
    args = (stopped, _HOST, _RUNNER, None, store)
    assert await orchestration._stop_host_runner_intentionally(*args)
    assert runner.stopped == []
    assert kept not in sessions._intentional_stop_sessions
    store.update_conversation(kept, archived=True)
    assert await orchestration._stop_host_runner_intentionally(*args)
    assert runner.stopped == [_RUNNER]


async def test_a_tripped_breaker_releases_only_its_session(
    pair: tuple[SqlAlchemyConversationStore, str, str], runner: SimpleNamespace
) -> None:
    store, tripped, _kept = pair
    actions = ServerBreakerActions(
        conversation_store=store, runner_router=object(), host_registry=None, agent_store=None
    )
    await actions.hard_stop(tripped)
    assert runner.requests[-1] == ("DELETE", f"/v1/sessions/{tripped}")
    assert runner.stopped == []


@pytest.mark.parametrize("others_stay", [True, False])
async def test_a_relaunch_names_and_stops_the_old_runner_only_when_nobody_else_is_on_it(
    pair: tuple[SqlAlchemyConversationStore, str, str],
    runner: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    others_stay: bool,
) -> None:
    store, relaunched, other = pair
    if not others_stay:
        store.update_conversation(other, archived=True)
    spec = SimpleNamespace(
        executor=SimpleNamespace(type="omnigent", config={"harness": "acp:cloud"}), os_env=None
    )
    monkeypatch.setattr(shared_runners, "_load_spec", lambda _conv: spec)
    monkeypatch.setattr(helpers, "spawn_workspace_repo_record", lambda **_: None)
    # A runner that connects and leaves again while the session joins it.
    live = {"boot"}
    monkeypatch.setattr(
        session_live_state, "last_liveness_stamp", lambda rid: None if rid in live else 1
    )
    sent: list[Any] = []
    connection = SimpleNamespace(host_id=_HOST, owner=None, pending_launches={})
    connection.hello = HostHelloFrame(
        version="0", frame_protocol_version=1, name="h", shared_worker_agents=["cloud"]
    )

    async def admit(*_: Any, **__: Any) -> None:
        return None

    def send(_conn: object, text: str) -> None:
        frame = decode_host_frame(text)
        sent.append(frame)
        started = frame.join_runner_id or token_bound_runner_id(frame.binding_token)
        result = {"status": "launched", "runner_id": started}
        connection.pending_launches[frame.request_id].set_result(result)

    registry = SimpleNamespace(
        machine_launch_guard=None,
        autocompact_tokens=None,
        shared_runners=SharedRunners(lambda _rid: False, AsyncMock()),
        admit_launch=admit,
        send_text=send,
        mcp_disabled_servers_active_harnesses=lambda: None,
        thinking_summaries=lambda _conv: None,
    )
    attempt = await sessions._launch_runner_on_host(
        store.get_conversation(relaunched), store, registry, connection
    )
    for task in list(helpers._detached_supersede_stops):
        await task
    assert attempt.acknowledged and attempt.runner_id != _RUNNER
    [frame] = sent
    assert frame.shared_agent == "cloud"
    assert frame.superseded_runner_ids == (() if others_stay else (_RUNNER,))
    assert runner.stopped == ([] if others_stay else [_RUNNER])

    # One whose shared runner left while it joined goes on to a new one.
    third = store.create_conversation(host_id=_HOST, workspace="/work")
    current = registry.shared_runners
    usable = iter([True, True, False])
    monkeypatch.setattr(current, "usable", lambda _rid: next(usable, False))
    second = await sessions._launch_runner_on_host(third, store, registry, connection)
    assert [bool(sent[1].join_runner_id), bool(sent[2].join_runner_id)] == [True, False]
    assert second.runner_id == store.get_conversation(third.id).runner_id != attempt.runner_id
