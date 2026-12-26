"""Session subscriptions: one session hears when another ends a turn or blocks."""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import sqlalchemy as sa

from omnigent.entities import MessageData, NewConversationItem
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.harnesses.antigravity_native import reader
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.server import idle_queue, session_live_state, session_subscriptions
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.server.schemas import ErrorDetail
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store import MAX_SUBSCRIPTIONS_PER_SESSION
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_session
from tests.server.integration.test_managed_startup_inputs import auth_app as auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)
from tests.server.integration.test_session_worktree_create import (
    register_worktree_host as register_worktree_host,
)
from tests.server.routes.test_sessions_runner_relay import _ScriptedRunnerClient

pytestmark = pytest.mark.asyncio

_NATIVE = {"type": "omnigent", "config": {"harness": "claude-native"}}


class _Runner:
    """Stands in for every session's runner and records the messages it gets."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        if len(parts) < 4:  # a session-init notice, not an event
            return httpx.Response(200, json={})
        session_id = parts[3]
        self.events.append((session_id, json.loads(request.content)))
        return httpx.Response(200, json={"queued": False})

    def notices(self, session_id: str) -> list[str]:
        return [
            body["content"][0]["text"]
            for sid, body in self.events
            if sid == session_id and body.get("type") == "message"
        ]


@pytest.fixture
async def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runner]:
    fake = _Runner()

    async def get_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return fake.client

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    async with fake.client:
        yield fake


async def _settle() -> None:
    """Wait for the fire-and-forget deliveries scheduled so far."""
    for _ in range(5):
        await asyncio.sleep(0)
        await asyncio.gather(*list(session_subscriptions._tasks), return_exceptions=True)


async def _subscribe(client: httpx.AsyncClient, subscriber: str, target: str) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{subscriber}/subscriptions", json={"session_id": target}
    )


async def _status(client: httpx.AsyncClient, session_id: str, **data: Any) -> None:
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_session_status", "data": data},
    )
    assert response.status_code == 202, response.text


_finished = itertools.count(1)


async def _finish_turns(client: httpx.AsyncClient, *session_ids: str) -> None:
    """Report that each session's turn, started by the notice it just got, has ended."""
    for session_id in session_ids:
        await _status(
            client,
            session_id,
            status="idle",
            turn_completed=True,
            response_id=f"wake-{next(_finished)}",
        )
    await _settle()
    await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)


async def _turn_end(target: str, outcome: str, response_id: str) -> None:
    await session_subscriptions.record_turn_end(target, outcome, response_id)  # type: ignore[arg-type]
    await _settle()


async def _prompt_edge(target: str, elicitation_id: str, *, only: str | None = None) -> None:
    key = session_subscriptions._event_key("prompt", elicitation_id)
    await session_subscriptions._record(target, key, session_subscriptions._PROMPT, only=only)
    await _settle()


def _waiting(title: str, session_id: str) -> str:
    return (
        f"[System: session {title} ({session_id}) is waiting on a prompt. "
        "Read it with sys_session_get_info.]"
    )


def _prompt(elicitation_id: str, message: str) -> dict[str, Any]:
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"message": message},
    }


async def test_subscribing_is_idempotent_and_listed_until_unsubscribed(
    client: httpx.AsyncClient,
) -> None:
    watcher = (await create_test_session(client, title="watcher"))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]

    for _ in range(2):
        response = await _subscribe(client, watcher, worker)
        assert response.status_code == 200, response.text
        assert response.json() == {"subscriber_id": watcher, "session_id": worker}
    listing = await client.get(f"/v1/sessions/{watcher}/subscriptions")
    assert listing.json() == {
        "data": [{"subscriber_id": watcher, "session_id": worker}],
        "last_id": worker,
        "has_more": False,
    }

    for _ in range(2):
        deleted = await client.delete(f"/v1/sessions/{watcher}/subscriptions/{worker}")
        assert deleted.status_code == 204
    listing = await client.get(f"/v1/sessions/{watcher}/subscriptions")
    assert listing.json() == {"data": [], "last_id": None, "has_more": False}


async def test_subscribing_rejects_self_mutual_unknown_and_archived_sessions(
    client: httpx.AsyncClient,
) -> None:
    a = (await create_test_session(client))["id"]
    b = (await create_test_session(client))["id"]
    archived = (await create_test_session(client))["id"]
    with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 3600.0):
        await client.patch(f"/v1/sessions/{archived}", json={"archived": True})

    assert (await _subscribe(client, a, a)).status_code == 400
    assert (await _subscribe(client, a, "0" * 32)).status_code == 404
    assert (await _subscribe(client, "0" * 32, a)).status_code == 404
    assert (await _subscribe(client, a, archived)).status_code == 409
    assert (await _subscribe(client, a, b)).status_code == 200
    assert (await _subscribe(client, b, a)).status_code == 409
    orchestration._cancel_pending_archive_stop(archived)


async def test_subscribing_needs_edit_on_the_subscriber_and_read_on_the_target(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    readable, editable, foreign = (store.create_conversation().id for _ in range(3))
    for user in ("bob@example.com", "carol@example.com"):
        permissions.ensure_user(user)
    permissions.grant("bob@example.com", readable, LEVEL_READ)
    permissions.grant("bob@example.com", editable, LEVEL_EDIT)
    permissions.grant("carol@example.com", foreign, LEVEL_EDIT)
    bob = {"X-Forwarded-Email": "bob@example.com"}

    async def subscribe(subscriber: str, target: str) -> int:
        response = await auth_client.post(
            f"/v1/sessions/{subscriber}/subscriptions",
            json={"session_id": target},
            headers=bob,
        )
        return response.status_code

    assert await subscribe(readable, editable) == 403
    assert await subscribe(editable, foreign) == 404
    assert await subscribe(editable, readable) == 200
    unsubscribe = await auth_client.delete(
        f"/v1/sessions/{readable}/subscriptions/{editable}", headers=bob
    )
    assert unsubscribe.status_code == 403


@pytest.mark.parametrize(
    ("data", "outcome"),
    [
        ({"status": "idle", "turn_completed": True}, "completed"),
        ({"status": "idle", "turn_outcome": "cancelled"}, "cancelled"),
        ({"status": "failed"}, "failed"),
    ],
)
async def test_a_native_turn_end_reaches_the_subscriber_as_a_system_message(
    client: httpx.AsyncClient, runner: _Runner, data: dict[str, Any], outcome: str
) -> None:
    watcher = (await create_test_session(client, title="watcher"))["id"]
    worker = (await create_test_session(client, title="worker", executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)

    await _status(client, worker, response_id="resp_1", **data)
    await _settle()

    assert runner.notices(watcher) == [
        f"[System: session worker ({worker}) ended its turn ({outcome}). "
        "Read it with sys_session_get_history.]"
    ]


async def test_a_quiet_native_idle_is_not_a_turn_end(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)

    await _status(client, worker, status="idle", response_id="resp_1")
    await _settle()

    assert runner.notices(watcher) == []


async def test_a_repeated_turn_end_is_delivered_once(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)

    for _ in range(2):
        await _status(client, worker, status="idle", turn_completed=True, response_id="resp_1")
        await _settle()
    await _finish_turns(client, watcher)  # the first notice's turn ends
    await _status(client, worker, status="idle", turn_completed=True, response_id="resp_2")
    await _settle()

    assert len(runner.notices(watcher)) == 2


async def test_an_sdk_turn_end_relayed_by_the_runner_is_delivered_but_a_native_one_is_not(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    sdk = (await create_test_session(client, title="sdk"))["id"]
    native = (await create_test_session(client, title="native", executor=_NATIVE))["id"]
    for target in (sdk, native):
        await _subscribe(client, watcher, target)

    for target in (sdk, native):
        session_subscriptions.notify_turn_end(target, "completed", "resp_1", from_runner=True)
    await _settle()

    assert runner.notices(watcher) == [
        f"[System: session sdk ({sdk}) ended its turn (completed). "
        "Read it with sys_session_get_history.]"
    ]


@pytest.mark.parametrize(
    ("terminal", "status", "outcome"),
    [
        ("completed", "idle", "completed"),
        ("cancelled", "idle", "cancelled"),
        ("failed", "failed", "failed"),
    ],
)
async def test_the_relay_turn_end_of_an_sdk_session_reaches_subscribers(
    db_uri: str, terminal: str, status: str, outcome: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    watcher = store.create_conversation()
    worker = store.create_conversation(title="worker")
    store.add_session_subscription(watcher.id, worker.id)
    posted: list[tuple[str, str]] = []

    async def post(session_id: str, _user_id: str | None, text: str, **_kwargs: Any) -> None:
        posted.append((session_id, text))

    session_subscriptions.configure(store, None, post)
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.in_progress", "response": {"id": "turn-1"}},
        {"type": f"response.{terminal}", "response": {"id": "turn-1"}},
        {"type": "session.status", "status": status},
        {"type": "session.status", "status": status},
    ]
    try:
        await orchestration._relay_runner_stream_once(
            worker.id, _ScriptedRunnerClient(release, events), store
        )
        await _settle()
    finally:
        session_subscriptions.configure(None, None, None)

    assert posted == [
        (
            watcher.id,
            f"[System: session worker ({worker.id}) ended its turn ({outcome}). "
            "Read it with sys_session_get_history.]",
        )
    ]


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (ErrorDetail(code="runner_disconnected", message="lost"), "failed"),
        (orchestration._RUNNER_STOPPED_MID_TURN, "cancelled"),
    ],
)
async def test_a_runner_lost_mid_turn_tells_subscribers(
    client: httpx.AsyncClient,
    runner: _Runner,
    db_uri: str,
    error: ErrorDetail,
    outcome: str,
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    await _subscribe(client, watcher, worker)

    await orchestration._notify_parent_of_lost_subagent(
        worker, error, SqlAlchemyConversationStore(db_uri)
    )
    await _settle()

    assert runner.notices(watcher) == [
        f"[System: session worker ({worker}) ended its turn ({outcome}). "
        "Read it with sys_session_get_history.]"
    ]


async def test_a_prompt_is_delivered_once_and_a_new_subscriber_hears_a_pending_one(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    early = (await create_test_session(client))["id"]
    late = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    await _subscribe(client, early, worker)

    for _ in range(2):
        pending_elicitations.record_publish(worker, _prompt("elicit_1", "Run rm -rf build?"))
        await _settle()
    await _subscribe(client, late, worker)
    await _settle()

    notice = _waiting("worker", worker)
    assert runner.notices(early) == [notice]
    assert runner.notices(late) == [notice]


async def test_a_prompt_published_off_the_event_loop_is_still_delivered(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    await _subscribe(client, watcher, worker)
    session_subscriptions.set_loop(asyncio.get_running_loop())

    try:
        await asyncio.to_thread(
            pending_elicitations.record_publish, worker, _prompt("elicit_1", "Allow it?")
        )
        await _settle()
    finally:
        session_subscriptions.set_loop(None)

    assert runner.notices(watcher) == [_waiting("worker", worker)]


async def test_only_a_pending_prompt_is_delivered_on_subscribe(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, executor=_NATIVE))["id"]
    await _status(client, worker, status="idle", turn_completed=True, response_id="resp_1")

    await _subscribe(client, watcher, worker)
    await _settle()

    assert runner.notices(watcher) == []


async def test_two_subscribers_and_three_targets_each_hear_every_event(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watchers = [(await create_test_session(client))["id"] for _ in range(2)]
    workers = [(await create_test_session(client, executor=_NATIVE))["id"] for _ in range(3)]
    for watcher in watchers:
        for worker in workers:
            await _subscribe(client, watcher, worker)

    for worker in workers:
        await _status(client, worker, status="idle", turn_completed=True, response_id="resp_1")
        await _settle()
        await _finish_turns(client, *watchers)  # each notice's turn ends before the next

    for watcher in watchers:
        heard = runner.notices(watcher)
        assert len(heard) == 3
        assert {worker for worker in workers if any(worker in n for n in heard)} == set(workers)


async def test_subscribing_leaves_the_watched_session_unchanged(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client))["id"]
    before = await client.get(f"/v1/sessions/{worker}")

    await _subscribe(client, watcher, worker)

    after = await client.get(f"/v1/sessions/{worker}")
    keys = ("parent_session_id", "runner_id", "host_id", "kind", "labels", "status")
    assert {k: after.json()[k] for k in keys} == {k: before.json()[k] for k in keys}
    store = SqlAlchemyConversationStore(db_uri)
    assert not store.list_child_conversation_ids_by_parent([watcher]).get(watcher)


async def _archive(client: httpx.AsyncClient, session_id: str, *, archived: bool = True) -> None:
    """Archive (or restore) a session and wait for its archive teardown."""
    with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
        response = await client.patch(f"/v1/sessions/{session_id}", json={"archived": archived})
        assert response.status_code == 200, response.text
        await asyncio.gather(*list(orchestration._detached_stop_tasks), return_exceptions=True)


@pytest.mark.parametrize("archived", ["subscriber", "target"])
async def test_archiving_the_subscriber_drops_the_subscription_and_the_target_keeps_it(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str, archived: str
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)

    await _archive(client, watcher if archived == "subscriber" else worker)

    store = SqlAlchemyConversationStore(db_uri)
    kept = archived == "target"
    assert store.list_session_subscriptions(watcher) == ([worker] if kept else [])
    assert store.list_session_subscribers(worker) == ([watcher] if kept else [])


async def test_a_restored_target_is_heard_again(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker", executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)

    await _archive(client, worker)
    await _archive(client, worker, archived=False)
    await _status(client, worker, status="idle", turn_completed=True, response_id="resp_1")
    await _settle()

    assert runner.notices(watcher) == [
        session_subscriptions.turn_notice("worker", worker, "completed")
    ]


@pytest.mark.parametrize("deleted", ["subscriber", "target"])
async def test_deleting_either_side_drops_the_subscription(
    client: httpx.AsyncClient, db_uri: str, deleted: str
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client))["id"]
    await _subscribe(client, watcher, worker)

    response = await client.delete(
        f"/v1/sessions/{watcher if deleted == 'subscriber' else worker}"
    )
    assert response.status_code in (200, 204), response.text

    store = SqlAlchemyConversationStore(db_uri)
    assert store.list_session_subscriptions(watcher) == []
    assert store.list_session_subscribers(worker) == []


async def test_the_agent_tools_subscribe_list_and_unsubscribe_the_calling_session(
    client: httpx.AsyncClient,
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client))["id"]

    async def call(tool: str, **args: Any) -> Any:
        output = await execute_tool(
            tool_name=tool,
            arguments=json.dumps(args),
            server_client=client,
            conversation_id=watcher,
            agent_spec=AgentSpec(spec_version=1),
        )
        return json.loads(output)

    assert await call("sys_session_subscribe", session_id=worker) == {
        "subscriber_id": watcher,
        "session_id": worker,
    }
    assert await call("sys_session_subscriptions") == {
        "data": [{"subscriber_id": watcher, "session_id": worker}],
        "last_id": worker,
        "has_more": False,
    }
    assert await call("sys_session_unsubscribe", session_id=worker) == {"unsubscribed": worker}
    assert await call("sys_session_subscriptions") == {
        "data": [],
        "last_id": None,
        "has_more": False,
    }
    refused = await call("sys_session_subscribe", session_id=watcher)
    assert refused["error"].startswith("sys_session_subscribe returned 400")


class _Poster:
    """Records posted notices; fails the first ``failures`` posts."""

    def __init__(self, failures: int = 0) -> None:
        self.failures = failures
        self.attempts = 0
        self.posted: list[tuple[str, str]] = []

    async def __call__(
        self, session_id: str, _user_id: str | None, text: str, **_kwargs: Any
    ) -> None:
        self.attempts += 1
        if self.failures:
            self.failures -= 1
            raise ConnectionError("subscriber host temporarily offline")
        self.posted.append((session_id, text))


@pytest.fixture
def outbox(db_uri: str) -> AsyncIterator[tuple[SqlAlchemyConversationStore, str, str]]:
    store = SqlAlchemyConversationStore(db_uri)
    watcher = store.create_conversation().id
    target = store.create_conversation(title="worker").id
    store.add_session_subscription(watcher, target)
    yield store, watcher, target
    session_subscriptions.configure(None, None, None)


async def test_a_replayed_older_prompt_is_not_delivered_again(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    for prompt in ("p1", "p2", "p1", "p2"):
        await _prompt_edge(target, prompt, only=watcher)

    assert len(poster.posted) == 2


async def test_a_replayed_older_turn_is_not_delivered_again(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, _watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    for response_id in ("resp_1", "resp_2", "resp_1"):
        await _turn_end(target, "completed", response_id)

    assert len(poster.posted) == 2


async def test_subscribing_again_with_two_pending_prompts_delivers_two_notices(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    pending_elicitations.record_publish(worker, _prompt("elicit_1", "First?"))
    pending_elicitations.record_publish(worker, _prompt("elicit_2", "Second?"))

    for _ in range(3):
        assert (await _subscribe(client, watcher, worker)).status_code == 200
        await _settle()
        await _finish_turns(client, watcher)  # the notice's turn ends

    assert runner.notices(watcher) == [_waiting("worker", worker)] * 2


async def test_a_recovered_subscriber_receives_the_notice_a_failed_post_left_pending(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)

    # The failed first post schedules the retry that _settle waits for.
    await _turn_end(target, "failed", "resp_1")
    assert poster.attempts == 2

    assert poster.posted == [
        (
            watcher,
            f"[System: session worker ({target}) ended its turn (failed). "
            "Read it with sys_session_get_history.]",
        )
    ]
    # Settled: neither a sweep nor a repeated edge posts it again.
    assert await session_subscriptions.retry_due_deliveries() == 0
    await _turn_end(target, "failed", "resp_1")
    assert len(poster.posted) == 1


async def test_a_notice_recorded_before_a_restart_is_posted_once_by_the_sweep(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _watcher, target = outbox
    session_subscriptions.configure(store, None, _Poster())

    async def crash(*_args: Any, **_kwargs: Any) -> None:
        raise asyncio.CancelledError  # the server dies between recording and posting

    monkeypatch.setattr(session_subscriptions, "_attempt", crash)
    await _turn_end(target, "completed", "resp_1")
    monkeypatch.undo()

    restarted = _Poster()
    session_subscriptions.configure(store, None, restarted)
    # Still leased to the dead attempt.
    assert await session_subscriptions.retry_due_deliveries() == 0
    monkeypatch.setattr(session_subscriptions, "_LEASE_S", -1)
    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
        assert await session_subscriptions.retry_due_deliveries() == 0

    assert [notice for _, notice in restarted.posted] == [
        f"[System: session worker ({target}) ended its turn (completed). "
        "Read it with sys_session_get_history.]"
    ]


async def test_a_pending_notice_to_an_unsubscribed_session_is_dropped(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "completed", "resp_1")
    store.delete_session_subscription(watcher, target)

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        # The unsubscribe settled it, so no sweep takes it.
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert poster.posted == []


async def test_a_pending_notice_survives_its_target_being_archived(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "completed", "resp_1")
    # What archiving does: flag the target, then drop the subscriptions aimed at it.
    store.update_conversation(target, archived=True)
    store.delete_session_subscriptions_for(target)

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert poster.posted == [
        (
            watcher,
            f"[System: session worker ({target}) ended its turn (completed). "
            "Read it with sys_session_get_history.]",
        )
    ]


@pytest.mark.parametrize(
    "case",
    ["unsubscribe_then_archive", "subscriber_archive_then_restore", "target_archive_then_restore"],
)
async def test_only_the_target_archive_keeps_a_pending_notice(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "completed", "resp_1")
    if case == "unsubscribe_then_archive":
        store.delete_session_subscription(watcher, target)
    elif case == "subscriber_archive_then_restore":
        store.update_conversation(watcher, archived=True)
        store.delete_session_subscriptions_for(watcher)
        store.update_conversation(watcher, archived=False)
    store.update_conversation(target, archived=True)
    store.delete_session_subscriptions_for(target)
    if case == "target_archive_then_restore":
        store.update_conversation(target, archived=False)

    kept = case == "target_archive_then_restore"
    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == int(kept)
    assert bool(poster.posted) == kept


@pytest.mark.parametrize("side", ["subscriber", "target"])
async def test_a_pending_notice_is_not_posted_once_either_side_is_deleted(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
    side: str,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "completed", "resp_1")
    assert await store.delete_conversation(watcher if side == "subscriber" else target)
    if side == "subscriber":
        store.update_conversation(target, archived=True)

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        await session_subscriptions.retry_due_deliveries()
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert poster.posted == []


async def test_a_notice_kept_through_the_target_archive_still_checks_read_access(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "completed", "resp_1")
    store.update_conversation(target, archived=True)
    store.delete_session_subscriptions_for(target)
    calls: list[tuple[str, int]] = []

    def deny(owner: Any, target_id: str, level: int, *_stores: Any) -> bool:
        calls.append((target_id, level))
        return False

    monkeypatch.setattr(session_subscriptions, "_permission_store", object())
    monkeypatch.setattr(session_subscriptions, "check_session_access", deny)
    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert calls == [(target, LEVEL_READ)]
    assert poster.posted == []


async def test_a_claimed_notice_is_not_posted_once_its_subscriber_unsubscribes(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)
    await _turn_end(target, "completed", "resp_1")

    # A sweep claims the failed row, then pauses while the subscriber unsubscribes.
    lease = 10**10 + 60
    (delivery,) = store.claim_due_subscription_deliveries(now=10**10, lease_until=lease, limit=10)
    store.delete_session_subscription(watcher, target)
    await session_subscriptions._retry(store, delivery, lease_until=lease)

    assert poster.posted == []


@pytest.mark.parametrize("other_sweep_settles", [False, True], ids=["reclaimed", "settled"])
async def test_a_retry_whose_row_another_sweep_took_stops_before_preparing_it(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
    other_sweep_settles: bool,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)
    await _turn_end(target, "completed", "resp_1")

    # A sweep claims the failed row and pauses past its lease; another sweep takes it.
    lease = 10**10 + 60
    (delivery,) = store.claim_due_subscription_deliveries(now=10**10, lease_until=lease, limit=10)
    (taken,) = store.claim_due_subscription_deliveries(now=lease, lease_until=lease + 60, limit=10)
    if other_sweep_settles:
        store.settle_subscription_delivery(
            watcher, target, taken.event_key, settled_at=lease, leased_until=lease + 60
        )
    prepared: list[str] = []

    async def deliverable(*_args: Any) -> None:
        prepared.append("deliverable")

    async def busy(*_args: Any) -> bool:
        prepared.append("busy")
        return False

    monkeypatch.setattr(session_subscriptions, "_deliverable", deliverable)
    monkeypatch.setattr(session_subscriptions, "_busy_or_unknown", busy)
    await session_subscriptions._retry(store, delivery, lease_until=lease)

    assert prepared == []
    assert poster.posted == []


async def test_an_unsubscribe_while_a_notice_is_prepared_stops_its_post(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    render = session_subscriptions._render

    async def render_then_unsubscribe(*args: Any) -> str | None:
        store.delete_session_subscription(watcher, target)
        return await render(*args)

    monkeypatch.setattr(session_subscriptions, "_render", render_then_unsubscribe)
    await _turn_end(target, "completed", "resp_1")

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert poster.posted == []


async def test_an_attempt_whose_row_another_claimed_neither_posts_nor_settles_it(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    render = session_subscriptions._render
    stolen: list[Any] = []

    async def render_after_a_takeover(*args: Any) -> str | None:
        stolen.extend(
            store.claim_due_subscription_deliveries(now=10**10, lease_until=10**10, limit=10)
        )
        return await render(*args)

    monkeypatch.setattr(session_subscriptions, "_render", render_after_a_takeover)
    await _turn_end(target, "completed", "resp_1")

    assert len(stolen) == 1
    assert poster.posted == []
    # Still pending under the other claim, for that attempt to post.
    assert _deliveries(store)[session_subscriptions._event_key("turn", "resp_1")][:2] == (
        0,
        10**10,
    )


async def test_a_target_archived_while_its_turn_end_is_recorded_still_notifies(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    page = store.list_session_subscriber_settings

    def archive_after_the_page(*args: Any, **kwargs: Any) -> Any:
        subscribers = page(*args, **kwargs)
        # What archiving does: flag the target, then tear down its subscriptions.
        store.update_conversation(target, archived=True)
        store.delete_session_subscriptions_for(target)
        return subscribers

    monkeypatch.setattr(store, "list_session_subscriber_settings", archive_after_the_page)
    await _turn_end(target, "completed", "resp_1")

    assert poster.posted == [(watcher, _completed(target))]


async def test_more_than_a_thousand_subscribers_all_hear_a_fan_out(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = outbox
    watchers = [watcher]
    for _ in range(1001):
        subscriber = store.create_conversation().id
        store.add_session_subscription(subscriber, target)
        watchers.append(subscriber)
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    await _turn_end(target, "completed", "resp_1")

    assert sorted(session_id for session_id, _ in poster.posted) == sorted(watchers)


async def test_the_outbox_keeps_no_prompt_text_and_a_retry_names_the_current_title(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)
    pending_elicitations.record_publish(target, _prompt("elicit_secret", "Paste the API key?"))

    await _prompt_edge(target, "elicit_secret")
    with store._session("read outbox") as session:
        rows = session.execute(sa.text("SELECT * FROM session_subscription_deliveries")).all()
    assert len(rows) == 1
    assert "API key" not in repr(rows)

    store.update_conversation(target, title="renamed")
    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
    assert poster.posted == [(watcher, _waiting("renamed", target))]
    pending_elicitations.resolve(target, "elicit_secret")


async def test_a_notice_keeps_retrying_past_thirty_failures_until_the_subscriber_recovers(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=40)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    await _turn_end(target, "failed", "resp_1")
    for hour in range(1, 45):
        with patch.object(session_subscriptions.time, "time", lambda h=hour: 10**10 + h * 3600):
            await session_subscriptions.retry_due_deliveries()

    assert poster.attempts == 41
    assert [session_id for session_id, _ in poster.posted] == [watcher]


async def test_a_repeated_subscribe_or_republish_never_redelivers_a_prompt_still_pending(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    pending_elicitations.record_publish(worker, _prompt("elicit_1", "Proceed?"))
    await _subscribe(client, watcher, worker)
    await _settle()

    # Past the retention window the prompt's row survives while it is pending.
    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.prune_settled_deliveries() == 0
    await _subscribe(client, watcher, worker)
    pending_elicitations.record_publish(worker, _prompt("elicit_1", "Proceed?"))
    await _settle()
    assert runner.notices(watcher) == [_waiting("worker", worker)]

    pending_elicitations.resolve(worker, "elicit_1")
    # persist_pending_count writes on session_live_state's ordered background worker.
    await asyncio.wrap_future(session_live_state.submit("drain_pending_count", lambda: None))
    with patch.object(session_subscriptions.time, "time", lambda: 10**11):
        assert await session_subscriptions.prune_settled_deliveries() == 1


async def test_a_notice_to_a_native_subscriber_with_no_runner_stays_pending_until_it_returns(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher = (await create_test_session(client, executor=_NATIVE))["id"]
    target = (await create_test_session(client, title="worker"))["id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.add_session_subscription(watcher, target)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)

    async def offline(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", offline)
    await _turn_end(target, "completed", "resp_1")

    transcript = store.list_items(watcher, limit=100, order="asc").data
    assert [item.type for item in transcript if item.type == "error"] == []
    # Still pending: claim it now, as a sweep after the lease would, to retry below.
    due = store.claim_due_subscription_deliveries(now=10**10, lease_until=10**10, limit=10)
    assert len(due) == 1

    runner = _Runner()
    async with runner.client:

        async def online(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
            return runner.client

        monkeypatch.setattr(sessions_facade, "_get_runner_client", online)
        with patch.object(session_subscriptions.time, "time", lambda: 10**10 + 1):
            assert await session_subscriptions.retry_due_deliveries() == 1
    assert runner.notices(watcher) == [
        f"[System: session worker ({target}) ended its turn (completed). "
        "Read it with sys_session_get_history.]"
    ]


async def test_a_turn_end_that_cannot_be_recorded_fails_the_edge_and_its_retry_delivers(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker", executor=_NATIVE))["id"]
    await _subscribe(client, watcher, worker)
    edge = {"status": "idle", "turn_completed": True, "response_id": "resp_1"}

    def outage(*_args: Any, **_kwargs: Any) -> list[str]:
        raise ConnectionError("database briefly unavailable")

    with monkeypatch.context() as patched, pytest.raises(ConnectionError):
        patched.setattr(SqlAlchemyConversationStore, "enqueue_subscription_deliveries", outage)
        await client.post(
            f"/v1/sessions/{worker}/events",
            json={"type": "external_session_status", "data": edge},
        )
    await _status(client, worker, **edge)
    await _settle()

    assert runner.notices(watcher) == [
        f"[System: session worker ({worker}) ended its turn (completed). "
        "Read it with sys_session_get_history.]"
    ]


async def test_a_relayed_turn_end_retries_its_recording_until_it_lands(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_RETRY_BASE_S", 0)
    enqueue = store.enqueue_subscription_deliveries
    calls: list[str] = []

    def flaky(*args: Any, **kwargs: Any) -> list[str]:
        calls.append(args[2])
        if len(calls) == 1:
            raise ConnectionError("database briefly unavailable")
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(store, "enqueue_subscription_deliveries", flaky)
    session_subscriptions.notify_turn_end(target, "completed", "resp_1")
    await _settle()

    assert len(calls) == 2
    assert [session_id for session_id, _ in poster.posted] == [watcher]


async def test_a_native_permission_block_wakes_subscribers_once_and_replays_while_it_stands(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    early = (await create_test_session(client))["id"]
    late = (await create_test_session(client))["id"]
    after = (await create_test_session(client))["id"]
    worker = (await create_test_session(client, title="worker", executor=_NATIVE))["id"]
    await _subscribe(client, early, worker)

    for _ in range(2):
        await _status(
            client, worker, status="running", blocked_on="permission", response_id="resp_1"
        )
        await _settle()
        await _finish_turns(client, early)  # each notice's turn ends before the next
    await _subscribe(client, late, worker)
    await _settle()
    await _finish_turns(client, late)
    await _status(client, worker, status="running", response_id="resp_1")
    await _subscribe(client, after, worker)
    await _status(client, worker, status="running", blocked_on="permission", response_id="resp_2")
    await _settle()

    notice = _waiting("worker", worker)
    # The next turn's block is a new event; the repeated edge of the first is not.
    assert runner.notices(early) == [notice, notice]
    assert runner.notices(late) == [notice, notice]
    assert runner.notices(after) == [notice]


async def test_a_prompt_answered_while_the_subscriber_was_down_is_still_delivered(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)
    pending_elicitations.record_publish(target, _prompt("elicit_1", "Proceed?"))
    await _settle()
    pending_elicitations.resolve(target, "elicit_1")
    store.set_pending_elicitation_count(target, 0)

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
        assert await session_subscriptions.retry_due_deliveries() == 0
    assert poster.posted == [(watcher, _waiting("worker", target))]


async def test_a_subscription_that_would_close_a_loop_is_refused(
    client: httpx.AsyncClient,
) -> None:
    a, b, c = [(await create_test_session(client))["id"] for _ in range(3)]
    assert (await _subscribe(client, a, b)).status_code == 200
    assert (await _subscribe(client, b, c)).status_code == 200

    refused = await _subscribe(client, c, a)

    assert refused.status_code == 409
    assert "loop" in refused.text
    assert (await client.get(f"/v1/sessions/{c}/subscriptions")).json()["data"] == []


async def test_a_block_relayed_by_the_runner_reaches_subscribers_once(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    watcher = store.create_conversation()
    worker = store.create_conversation(title="worker")
    store.add_session_subscription(watcher.id, worker.id)
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    release = asyncio.Event()
    release.set()
    blocked = {"type": "session.status", "status": "running", "blocked_on": "permission"}
    try:
        await orchestration._relay_runner_stream_once(
            worker.id, _ScriptedRunnerClient(release, [blocked, blocked]), store
        )
        await _settle()
    finally:
        session_subscriptions.configure(None, None, None)

    assert poster.posted == [(watcher.id, _waiting("worker", worker.id))]


async def test_a_first_attempt_queued_past_its_lease_does_not_post_a_swept_row_again(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    queue = asyncio.Semaphore(0)
    monkeypatch.setattr(session_subscriptions, "_post_limit", queue)
    await session_subscriptions.record_turn_end(target, "completed", "resp_1")
    await asyncio.sleep(0)

    with patch.object(session_subscriptions.time, "time", lambda: 10**10):
        assert await session_subscriptions.retry_due_deliveries() == 1
        queue.release()
        await _settle()

    notice = session_subscriptions.turn_notice("worker", target, "completed")
    assert poster.posted == [(watcher, notice)]


async def test_a_relayed_block_republished_after_a_restart_reaches_only_a_new_subscriber(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = outbox
    late = store.create_conversation().id
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    session_subscriptions.notify_status(target, "permission", None)
    await _settle()

    # A restarted server starts empty; the reconnecting runner republishes its status.
    session_subscriptions.configure(store, None, poster)
    session_subscriptions.notify_status(target, "permission", None)
    await _settle()
    store.add_session_subscription(late, target)
    await session_subscriptions.record_pending_prompts(late, target)
    await _settle()

    notice = _waiting("worker", target)
    assert poster.posted == [(watcher, notice), (late, notice)]


async def test_a_retry_queued_past_its_lease_does_not_post_a_row_another_sweep_settled(
    outbox: tuple[SqlAlchemyConversationStore, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, watcher, target = outbox
    other = store.create_conversation().id
    store.add_session_subscription(other, target)
    store.enqueue_subscription_deliveries([watcher, other], target, "a" * 64, 1, due_at=0)
    calls: list[str] = []
    release = asyncio.Event()

    async def post(session_id: str, _user_id: str | None, _text: str, **_kwargs: Any) -> None:
        calls.append(session_id)
        if len(calls) == 1:
            await release.wait()

    monkeypatch.setattr(session_subscriptions, "_POST_CONCURRENCY", 1)
    session_subscriptions.configure(store, None, post)
    now = [10**9]
    with patch.object(session_subscriptions.time, "time", lambda: now[0]):
        first = asyncio.create_task(session_subscriptions.retry_due_deliveries())
        while not calls:
            await asyncio.sleep(0)
        # The first sweep's second row waits behind a slow post until its lease ends.
        now[0] += session_subscriptions._LEASE_S + 1
        assert await session_subscriptions.retry_due_deliveries() == 2
        release.set()
        await first

    queued = ({watcher, other} - {calls[0]}).pop()
    assert calls.count(queued) == 1


async def test_listing_shows_only_watched_sessions_the_caller_can_read(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    watcher = store.create_conversation().id
    targets = sorted(store.create_conversation().id for _ in range(3))
    for user in ("owner@example.com", "reader@example.com"):
        permissions.ensure_user(user)
    for session_id in (watcher, *targets):
        permissions.grant("owner@example.com", session_id, LEVEL_EDIT)
    permissions.grant("reader@example.com", watcher, LEVEL_READ)
    permissions.grant("reader@example.com", targets[2], LEVEL_READ)
    owner = {"X-Forwarded-Email": "owner@example.com"}
    reader = {"X-Forwarded-Email": "reader@example.com"}
    for target in targets:
        response = await auth_client.post(
            f"/v1/sessions/{watcher}/subscriptions", json={"session_id": target}, headers=owner
        )
        assert response.status_code == 200, response.text

    async def listing(headers: dict[str, str], **params: Any) -> dict[str, Any]:
        response = await auth_client.get(
            f"/v1/sessions/{watcher}/subscriptions", params=params, headers=headers
        )
        assert response.status_code == 200, response.text
        return response.json()

    def ids(page: dict[str, Any]) -> list[str]:
        return [row["session_id"] for row in page["data"]]

    assert ids(await listing(owner)) == targets
    # The two unreadable targets sort first; neither is listed nor a continuation key.
    first = await listing(reader, limit=1)
    assert (ids(first), first["last_id"], first["has_more"]) == ([targets[2]], targets[2], False)

    permissions.grant("reader@example.com", targets[0], LEVEL_READ)
    page = await listing(reader, limit=1)
    assert (ids(page), page["last_id"], page["has_more"]) == ([targets[0]], targets[0], True)
    rest = await listing(reader, limit=1, after=page["last_id"])
    assert (ids(rest), rest["has_more"]) == ([targets[2]], False)

    permissions.revoke("reader@example.com", targets[0])
    assert ids(await listing(reader)) == [targets[2]]


async def test_a_full_subscriber_refuses_a_subscribe_and_bounds_its_listing_scan(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    watcher, target = (store.create_conversation().id for _ in range(2))
    for user in ("owner@example.com", "reader@example.com"):
        permissions.ensure_user(user)
    for session_id in (watcher, target):
        permissions.grant("owner@example.com", session_id, LEVEL_EDIT)
    permissions.grant("reader@example.com", watcher, LEVEL_EDIT)
    # Watched sessions neither user can read fill the subscriber to the cap.
    for index in range(MAX_SUBSCRIPTIONS_PER_SESSION):
        store.add_session_subscription(watcher, f"{index + 1:032x}")

    refused = await auth_client.post(
        f"/v1/sessions/{watcher}/subscriptions",
        json={"session_id": target},
        headers={"X-Forwarded-Email": "owner@example.com"},
    )
    assert refused.status_code == 409
    assert f"already watches {MAX_SUBSCRIPTIONS_PER_SESSION} sessions" in refused.text

    listed = SqlAlchemyConversationStore.list_session_subscriptions
    scanned: list[str] = []

    def counted(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> list[str]:
        rows = listed(self, *args, **kwargs)
        scanned.extend(rows)
        return rows

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_session_subscriptions", counted)
    page = await auth_client.get(
        f"/v1/sessions/{watcher}/subscriptions",
        params={"limit": 1},
        headers={"X-Forwarded-Email": "reader@example.com"},
    )
    assert page.status_code == 200, page.text
    assert page.json()["data"] == []
    assert len(scanned) <= MAX_SUBSCRIPTIONS_PER_SESSION


async def test_a_bare_runner_failure_status_reaches_subscribers_once(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    watcher = store.create_conversation()
    worker = store.create_conversation(title="worker", harness_override="claude-native")
    store.add_session_subscription(watcher.id, worker.id)
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    release = asyncio.Event()
    release.set()
    # What the runner publishes when a required terminal exits mid-turn: no
    # terminal response event precedes it.
    failed = {
        "type": "session.status",
        "status": "failed",
        "error": {"code": "required_terminal_exited", "message": "Native terminal exited"},
    }
    try:
        await orchestration._relay_runner_stream_once(
            worker.id,
            _ScriptedRunnerClient(
                release, [{"type": "session.status", "status": "running"}, failed, failed]
            ),
            store,
        )
        await _settle()
    finally:
        session_subscriptions.configure(None, None, None)

    notice = session_subscriptions.turn_notice("worker", worker.id, "failed")
    assert poster.posted == [(watcher.id, notice)]


_QUIET_S = 300
_T0 = 10**10


@pytest.fixture
def quiet_outbox(
    outbox: tuple[SqlAlchemyConversationStore, str, str], monkeypatch: pytest.MonkeyPatch
) -> tuple[SqlAlchemyConversationStore, str, str]:
    """The outbox with a debounced subscription and no in-process timers."""
    store, watcher, target = outbox
    store.add_session_subscription(watcher, target, quiet_seconds=_QUIET_S)
    monkeypatch.setattr(session_subscriptions, "_wake_at", lambda _due: None)
    return store, watcher, target


async def _at(seconds: int, step: Callable[[], Awaitable[Any]]) -> Any:
    """Run *step* with the delivery module's clock at ``_T0 + seconds``."""
    with patch.object(session_subscriptions.time, "time", lambda: _T0 + seconds):
        return await step()


def _sweep(seconds: int) -> Awaitable[int]:
    return _at(seconds, session_subscriptions.retry_due_deliveries)


def _deliveries(store: SqlAlchemyConversationStore) -> dict[str, tuple[int, int, int]]:
    """Each outbox row's event key mapped to its (state, due_at, attempts)."""
    query = "SELECT event_key, state, due_at, attempts FROM session_subscription_deliveries"
    with store._session("read outbox") as session:
        rows = session.execute(sa.text(query)).all()
    return {row.event_key: (row.state, row.due_at, row.attempts) for row in rows}


def _completed(target: str) -> str:
    return session_subscriptions.turn_notice("worker", target, "completed")


def _reply(store: SqlAlchemyConversationStore, target: str, text: str) -> None:
    """Append an assistant reply to the target's transcript."""
    content = [{"type": "output_text", "text": text}]
    reply = MessageData(role="assistant", agent="worker", content=content)
    store.append(target, [NewConversationItem(type="message", response_id="r1", data=reply)])


async def test_quiet_seconds_is_stored_listed_updated_and_bounded(
    client: httpx.AsyncClient,
) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client))["id"]
    url = f"/v1/sessions/{watcher}/subscriptions"
    debounced = {"subscriber_id": watcher, "session_id": worker, "quiet_seconds": 300}

    subscribed = await client.post(url, json={"session_id": worker, "quiet_seconds": 300})
    assert subscribed.status_code == 200, subscribed.text
    assert subscribed.json() == debounced
    assert (await client.get(url)).json()["data"] == [debounced]

    await client.post(url, json={"session_id": worker, "quiet_seconds": 60})
    assert (await client.get(url)).json()["data"][0]["quiet_seconds"] == 60
    for cleared in ({"quiet_seconds": 0}, {}):
        await client.post(url, json={"session_id": worker, **cleared})
        assert (await client.get(url)).json()["data"] == [
            {"subscriber_id": watcher, "session_id": worker}
        ]
    for invalid in (-1, 86401, "soon"):
        refused = await client.post(url, json={"session_id": worker, "quiet_seconds": invalid})
        assert refused.status_code in (400, 422), refused.text


async def test_a_debounced_subscriber_hears_once_for_two_quick_turn_ends(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    await _at(10, lambda: _turn_end(target, "completed", "resp_2"))
    assert poster.posted == []

    # The first end's hold is over, but the second end replaced it.
    assert await _sweep(_QUIET_S + 1) == 0
    assert await _sweep(10 + _QUIET_S) == 1
    assert await _sweep(10**6) == 0

    assert poster.posted == [(watcher, _completed(target))]
    second = session_subscriptions._event_key("turn", "resp_2")
    assert _deliveries(store)[second][0] == 1


@pytest.mark.parametrize(("edge", "last_reply"), [("completed", "DONE: merged"), ("failed", None)])
async def test_a_later_end_posted_at_once_settles_the_held_end(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str], edge: str, last_reply: str | None
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    if last_reply is not None:
        _reply(store, target, last_reply)
    await _at(10, lambda: _turn_end(target, edge, "resp_2"))
    assert await _sweep(10**6) == 0

    assert poster.posted == [(watcher, session_subscriptions.turn_notice("worker", target, edge))]


async def test_a_hold_is_extended_while_a_child_of_the_target_runs_without_inflating_backoff(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    child = store.create_conversation(kind="sub_agent", parent_conversation_id=target).id
    store.set_session_live_status(child, "running")
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    key = session_subscriptions._event_key("turn", "resp_1")

    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    assert await _sweep(_QUIET_S) == 1
    assert poster.attempts == 0
    assert _deliveries(store)[key] == (0, _T0 + 2 * _QUIET_S, 0)

    store.set_session_live_status(child, "idle")
    store.set_session_live_status(target, "idle")
    assert await _sweep(2 * _QUIET_S - 1) == 0
    assert await _sweep(2 * _QUIET_S) == 1
    # The first real post failed: its backoff is a first attempt's, not the hold's claims'.
    assert poster.attempts == 1
    assert _deliveries(store)[key] == (0, _T0 + 2 * _QUIET_S + 1, 1)
    assert await _sweep(2 * _QUIET_S + 1) == 1

    assert poster.posted == [(watcher, _completed(target))]


async def test_a_hold_is_extended_while_the_target_itself_runs(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, _watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    store.set_session_live_status(target, "running")

    assert await _sweep(_QUIET_S) == 1
    assert poster.posted == []
    key = session_subscriptions._event_key("turn", "resp_1")
    assert _deliveries(store)[key] == (0, _T0 + 2 * _QUIET_S, 0)


async def test_a_failed_busy_check_extends_the_hold_instead_of_posting(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    key = session_subscriptions._event_key("turn", "resp_1")
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))

    async def unavailable(*_args: object) -> bool:
        raise RuntimeError("store unavailable")

    with patch.object(session_subscriptions, "_busy", unavailable):
        assert await _sweep(_QUIET_S) == 1
    assert poster.posted == []
    assert _deliveries(store)[key] == (0, _T0 + 2 * _QUIET_S, 0)

    assert await _sweep(2 * _QUIET_S) == 1
    assert poster.posted == [(watcher, _completed(target))]


async def test_a_debounced_subscriber_of_a_quiet_target_hears_once_after_the_hold(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    assert await _sweep(_QUIET_S - 1) == 0
    assert poster.posted == []
    assert await _sweep(_QUIET_S) == 1
    assert await _sweep(10**6) == 0

    assert poster.posted == [(watcher, _completed(target))]


@pytest.mark.parametrize(
    ("edge", "last_reply"),
    [
        ("failed", None),
        ("cancelled", None),
        ("prompt", None),
        ("completed", "Merged the fix.\nDONE: PR is green"),
        ("completed", "USER NEEDED: which region?"),
        ("completed", "Waiting on CI.\n  PARKED until tomorrow"),
    ],
)
async def test_failures_cancels_prompts_and_named_ends_skip_the_hold(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str], edge: str, last_reply: str | None
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    if last_reply is not None:
        _reply(store, target, last_reply)

    if edge == "prompt":
        await _prompt_edge(target, "elicit_1")
    else:
        await _turn_end(target, edge, "resp_1")

    assert [session_id for session_id, _ in poster.posted] == [watcher]


async def test_a_completed_end_without_a_named_line_is_held(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, _watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    _reply(store, target, "Not DONE yet, still going.")

    await _turn_end(target, "completed", "resp_1")

    assert poster.posted == []


async def test_a_plain_subscription_never_reads_the_transcript_for_markers(
    outbox: tuple[SqlAlchemyConversationStore, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, watcher, target = outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)

    async def unreadable(*_args: object) -> bool:
        raise AssertionError("read the transcript for a plain subscription")

    monkeypatch.setattr(session_subscriptions, "_names_a_settled_end", unreadable)
    await _turn_end(target, "completed", "resp_1")

    assert poster.posted == [(watcher, _completed(target))]


async def test_a_held_notice_is_delivered_by_the_sweep_after_a_restart(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    session_subscriptions.configure(store, None, _Poster())
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))

    restarted = _Poster()
    session_subscriptions.configure(store, None, restarted)
    assert await _sweep(_QUIET_S) == 1
    assert await _sweep(10**6) == 0

    assert restarted.posted == [(watcher, _completed(target))]


@pytest.mark.parametrize(("archived", "posts"), [(True, False), (False, True)])
async def test_a_held_completed_notice_is_dropped_only_for_an_archived_target(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
    archived: bool,
    posts: bool,
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    store.update_conversation(target, archived=archived)

    await _sweep(_QUIET_S)
    await _sweep(10**6)

    assert poster.posted == ([(watcher, _completed(target))] if posts else [])
    # Settled either way: the row is not left pending for another sweep.
    assert _deliveries(store)[session_subscriptions._event_key("turn", "resp_1")][0] == 1


@pytest.mark.parametrize("edge", ["failed", "cancelled", "prompt"])
async def test_an_immediate_notice_retried_after_archival_still_posts(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
    edge: str,
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster(failures=1)
    session_subscriptions.configure(store, None, poster)
    if edge == "prompt":
        await _at(0, lambda: _prompt_edge(target, "elicit_1"))
    else:
        await _at(0, lambda: _turn_end(target, edge, "resp_1"))
    assert poster.posted == []  # the first post failed; the row waits for a retry
    store.update_conversation(target, archived=True)

    await _sweep(10**6)

    text = (
        _waiting("worker", target)
        if edge == "prompt"
        else (session_subscriptions.turn_notice("worker", target, edge))
    )
    assert poster.posted == [(watcher, text)]


async def test_a_turn_recorded_after_the_target_is_restored_posts(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    store.update_conversation(target, archived=True)
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    store.update_conversation(target, archived=False)
    await _at(0, lambda: _turn_end(target, "completed", "resp_2"))

    await _sweep(_QUIET_S)
    await _sweep(10**6)

    assert poster.posted == [(watcher, _completed(target))]


async def test_a_held_notice_waits_for_a_restored_target_that_runs_again(
    quiet_outbox: tuple[SqlAlchemyConversationStore, str, str],
) -> None:
    store, watcher, target = quiet_outbox
    poster = _Poster()
    session_subscriptions.configure(store, None, poster)
    await _at(0, lambda: _turn_end(target, "completed", "resp_1"))
    store.update_conversation(target, archived=True)
    store.delete_session_subscriptions_for(target)
    store.update_conversation(target, archived=False)
    store.set_session_live_status(target, "running")

    assert await _sweep(_QUIET_S) == 1
    assert poster.posted == []
    store.set_session_live_status(target, "idle")
    assert await _sweep(2 * _QUIET_S) == 1
    assert poster.posted == [(watcher, _completed(target))]


async def test_the_subscribe_tool_passes_quiet_seconds(client: httpx.AsyncClient) -> None:
    watcher = (await create_test_session(client))["id"]
    worker = (await create_test_session(client))["id"]

    output = await execute_tool(
        tool_name="sys_session_subscribe",
        arguments=json.dumps({"session_id": worker, "quiet_seconds": 120}),
        server_client=client,
        conversation_id=watcher,
        agent_spec=AgentSpec(spec_version=1),
    )

    expected = {"subscriber_id": watcher, "session_id": worker, "quiet_seconds": 120}
    assert json.loads(output) == expected


async def test_a_subscription_notice_waits_for_a_busy_subscriber_to_settle(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    watcher = (await create_test_session(client, title="watcher", executor=_NATIVE))["id"]
    worker = (await create_test_session(client, title="worker"))["id"]
    await _status(client, watcher, status="running", response_id="turn_1")
    post = session_subscriptions._post_message
    assert post is not None

    await post(watcher, None, "[System: session worker ended its turn (completed).]")

    # The wake defaults to queue_on_idle: held, not pasted into the running turn.
    assert runner.notices(watcher) == []
    await _status(client, watcher, status="idle", turn_completed=True, response_id="turn_1")
    await _settle()
    await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)
    assert runner.notices(watcher) == ["[System: session worker ended its turn (completed).]"]
    assert worker


async def _busy_watcher(client: httpx.AsyncClient, *targets: str) -> str:
    watcher = (await create_test_session(client, title="watcher", executor=_NATIVE))["id"]
    for target in targets:
        await _subscribe(client, watcher, target)
    await _status(client, watcher, status="running", response_id="turn_1")
    return watcher


async def _held_texts(client: httpx.AsyncClient, session_id: str) -> list[str]:
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert snapshot["pending_inputs_count"] == len(snapshot["pending_inputs"])
    return [item["content"][0]["text"] for item in snapshot["pending_inputs"]]


async def test_repeated_turn_ends_wait_for_a_busy_subscriber_as_one_notice_per_target(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    workers = [(await create_test_session(client, title=name))["id"] for name in ("one", "two")]
    watcher = await _busy_watcher(client, *workers)

    for turn in range(4):
        for worker in workers:
            await _turn_end(worker, "completed", f"resp_{turn}")
    await _turn_end(workers[0], "failed", "resp_failed")
    await _prompt_edge(workers[0], "prompt_1")
    await _prompt_edge(workers[0], "prompt_2")

    held = await _held_texts(client, watcher)
    assert held == [
        session_subscriptions.turn_notice("one", workers[0], "completed"),
        session_subscriptions.turn_notice("two", workers[1], "completed"),
        session_subscriptions.turn_notice("one", workers[0], "failed"),
        _waiting("one", workers[0]),
        _waiting("one", workers[0]),  # every prompt is its own event
    ]
    for _ in held:
        await _finish_turns(client, watcher)
    assert runner.notices(watcher) == held
    # A turn that ends once the earlier notice went out is news again.
    await _finish_turns(client, watcher)
    await _turn_end(workers[0], "completed", "resp_later")
    assert runner.notices(watcher) == [*held, held[0]]


async def test_identical_messages_from_people_are_never_coalesced(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = (await create_test_session(client, title="worker"))["id"]
    watcher = await _busy_watcher(client, worker)
    text = session_subscriptions.turn_notice("worker", worker, "completed")
    await _turn_end(worker, "completed", "resp_1")
    for _ in range(2):
        response = await client.post(
            f"/v1/sessions/{watcher}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "delivery": "queue_on_idle",
            },
        )
        assert response.json()["held"] is True

    assert await _held_texts(client, watcher) == [text] * 3


async def test_unsubscribing_drops_the_notices_still_waiting_from_that_target_only(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    workers = [(await create_test_session(client, title=name))["id"] for name in ("one", "two")]
    watcher = await _busy_watcher(client, *workers)
    for worker in workers:
        await _turn_end(worker, "completed", "resp_1")
    await _prompt_edge(workers[0], "prompt_1")

    response = await client.delete(f"/v1/sessions/{watcher}/subscriptions/{workers[0]}")

    assert response.status_code == 204, response.text
    kept = [session_subscriptions.turn_notice("two", workers[1], "completed")]
    assert await _held_texts(client, watcher) == kept
    await _finish_turns(client, watcher)
    await _finish_turns(client, watcher)
    assert runner.notices(watcher) == kept


async def test_a_notice_saved_as_its_subscriber_unsubscribes_is_not_delivered(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    worker = (await create_test_session(client, title="worker"))["id"]
    watcher = await _busy_watcher(client, worker)
    await _turn_end(worker, "completed", "resp_1")
    # The post was past its subscription check, so the unsubscribe found nothing held.
    SqlAlchemyConversationStore(db_uri).delete_session_subscription(watcher, worker)

    await _finish_turns(client, watcher)

    assert runner.notices(watcher) == []


# --- atomic subscribe on create, and claude-cloud turn ends ---------------------------

_CLOUD = "acp:claude-cloud"


async def _create_child(client: httpx.AsyncClient, agent_id: str, **body: Any) -> httpx.Response:
    return await client.post("/v1/sessions", json={"agent_id": agent_id, **body})


async def _sessions(client: httpx.AsyncClient) -> set[str]:
    listed = (await client.get("/v1/sessions", params={"limit": 100})).json()
    return {row["id"] for row in listed["data"]}


def _failed_notice(title: str, session_id: str) -> str:
    return session_subscriptions.turn_notice(title, session_id, "failed")


async def test_atomic_subscribe_stores_the_row_before_the_first_input_is_delivered(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = await create_test_session(client, title="caller")
    seen: list[httpx.Response] = []
    real_dispatch = orchestration._dispatch_session_event_to_runner

    async def dispatch(session_id: str, *args: Any, **kwargs: Any) -> Any:
        seen.append(await client.get(f"/v1/sessions/{caller['id']}/subscriptions"))
        return await real_dispatch(session_id, *args, **kwargs)

    monkeypatch.setattr(orchestration, "_dispatch_session_event_to_runner", dispatch)
    monkeypatch.setattr(orchestration, "_get_runner_client", sessions_facade._get_runner_client)

    created = await _create_child(
        client,
        caller["agent_id"],
        parent_session_id=caller["id"],
        subscribe=True,
        subscribe_quiet_seconds=30,
        initial_items=[
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "go"}]},
            }
        ],
    )

    assert created.status_code in (200, 201), created.text
    child = created.json()["id"]
    listed = (await client.get(f"/v1/sessions/{caller['id']}/subscriptions")).json()
    assert listed["data"] == [
        {"subscriber_id": caller["id"], "session_id": child, "quiet_seconds": 30}
    ]
    assert seen, "the first input was never dispatched"
    assert [row["session_id"] for row in seen[0].json()["data"]] == [child]


async def test_atomic_subscribe_is_off_by_default(client: httpx.AsyncClient) -> None:
    caller = await create_test_session(client)
    created = await _create_child(client, caller["agent_id"], parent_session_id=caller["id"])

    assert created.status_code in (200, 201), created.text
    assert (await client.get(f"/v1/sessions/{caller['id']}/subscriptions")).json()["data"] == []


async def test_atomic_subscribe_a_launcher_session_is_subscribed_without_a_parent(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    launcher = await create_test_session(client, title="launcher")

    created = await _create_child(
        client,
        launcher["agent_id"],
        created_by_session_id=launcher["id"],
        subscribe=True,
        title="standalone",
    )

    assert created.status_code == 201, created.text
    child = created.json()
    assert child["parent_session_id"] is None
    listed = (await client.get(f"/v1/sessions/{launcher['id']}/subscriptions")).json()
    assert [row["session_id"] for row in listed["data"]] == [child["id"]]
    helpers = orchestration_helpers()
    helpers._publish_status(child["id"], "failed", failure_origin="host_launch_failed")
    await _settle()
    assert runner.notices(launcher["id"]) == [_failed_notice(child["title"], child["id"])]


def orchestration_helpers() -> Any:
    from omnigent.server.routes._sessions import helpers

    return helpers


async def test_atomic_subscribe_refusals_leave_no_session_behind(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = await create_test_session(client, title="caller")
    archived = await create_test_session(client, title="archived")
    with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 3600.0):
        await client.patch(f"/v1/sessions/{archived['id']}", json={"archived": True})
    before = await _sessions(client)
    agent = caller["agent_id"]

    no_creator = await _create_child(client, agent, subscribe=True)
    quiet_alone = await _create_child(
        client, agent, parent_session_id=caller["id"], subscribe_quiet_seconds=5
    )
    too_long = await _create_child(
        client,
        agent,
        parent_session_id=caller["id"],
        subscribe=True,
        subscribe_quiet_seconds=10**9,
    )
    negative = await _create_child(
        client, agent, parent_session_id=caller["id"], subscribe=True, subscribe_quiet_seconds=-1
    )
    archived_creator = await _create_child(
        client, agent, parent_session_id=archived["id"], subscribe=True
    )
    unknown_creator = await _create_child(
        client, agent, parent_session_id="0" * 32, subscribe=True
    )
    other = await create_test_session(client)
    await _subscribe(client, caller["id"], other["id"])
    monkeypatch.setattr(sessions_facade.routes_core, "MAX_SUBSCRIPTIONS_PER_SESSION", 1)
    full = await _create_child(client, agent, parent_session_id=caller["id"], subscribe=True)

    assert no_creator.status_code == 400, no_creator.text
    assert quiet_alone.status_code == 422, quiet_alone.text
    assert too_long.status_code == 422, too_long.text
    assert negative.status_code == 422, negative.text
    assert archived_creator.status_code in (404, 409), archived_creator.text
    assert unknown_creator.status_code == 404, unknown_creator.text
    assert full.status_code == 409, full.text
    assert await _sessions(client) == before | {other["id"]}
    orchestration._cancel_pending_archive_stop(archived["id"])


async def test_atomic_subscribe_a_full_subscriber_found_at_insert_time_rolls_back(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import sqlalchemy_store

    caller = await create_test_session(client, title="caller")
    other = await create_test_session(client)
    await _subscribe(client, caller["id"], other["id"])
    before = await _sessions(client)
    # The route's own check still sees room; only the create's transaction sees it full.
    monkeypatch.setattr(sqlalchemy_store, "MAX_SUBSCRIPTIONS_PER_SESSION", 1)

    full = await _create_child(
        client, caller["agent_id"], parent_session_id=caller["id"], subscribe=True
    )

    assert full.status_code == 409, full.text
    assert await _sessions(client) == before
    store = SqlAlchemyConversationStore(db_uri)
    assert store.list_session_subscriptions(caller["id"], limit=10) == [other["id"]]


_STORE_METHODS = ["create_conversation", "create_session_with_agent"]
_STORE_AGENT = "0000000000000000000000000000000a"


@pytest.fixture(params=["shared", "separate"])
def either_store(request: pytest.FixtureRequest, db_uri: str, tmp_path: Path) -> Any:
    """A store whose conversation rows share the metadata database, or sit in their own."""
    conversations = None if request.param == "shared" else f"sqlite:///{tmp_path / 'c.db'}"
    return SqlAlchemyConversationStore(db_uri, conversation_storage_location=conversations)


def _store_create(
    store: SqlAlchemyConversationStore,
    method: str,
    new_id: str,
    subscription: tuple[str, int | None] | None,
) -> Any:
    if method == "create_conversation":
        return store.create_conversation(conversation_id=new_id, initial_subscription=subscription)
    return store._create_session_with_agent_with_id(
        new_id,
        agent_id=uuid.uuid4().hex,
        agent_name="a",
        agent_bundle_location=f"{_STORE_AGENT}/bundle1",
        agent_description=None,
        initial_subscription=subscription,
    )


@pytest.mark.parametrize("method", _STORE_METHODS)
async def test_atomic_subscribe_store_subscribes_before_the_session_can_be_seen(
    either_store: SqlAlchemyConversationStore, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import sqlalchemy_store

    store = either_store
    watcher = store.create_conversation()
    new_id = uuid.uuid4().hex
    seen: list[tuple[str, bool, bool]] = []
    real = sqlalchemy_store.run_write_transaction

    def spy(factory: Any, name: str, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if "conversation" in name or "session_with_agent" in name:
            seen.append(
                (
                    name,
                    new_id in store.list_session_subscriptions(watcher.id, limit=10),
                    store.get_conversation(new_id) is not None,
                )
            )
        return real(factory, name, fn, *args, **kwargs)

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", spy)

    _store_create(store, method, new_id, (watcher.id, 7))

    # At every write of the new session (including the one after its row is already
    # committed and listable) the subscription exists.
    assert len(seen) == 2 and all(subscribed for _, subscribed, _ in seen), seen
    assert seen[1][2], "the window between the two commits was not exercised"
    assert [s.quiet_seconds for s in store.list_session_subscription_settings(watcher.id)] == [7]


@pytest.mark.parametrize("method", _STORE_METHODS)
async def test_atomic_subscribe_store_concurrent_creates_cannot_exceed_the_limit(
    either_store: SqlAlchemyConversationStore, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.stores.conversation_store import SubscriptionLimitError, sqlalchemy_store

    store = either_store
    monkeypatch.setattr(sqlalchemy_store, "MAX_SUBSCRIPTIONS_PER_SESSION", 1)
    watcher = store.create_conversation()
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    guarded: list[str] = []
    real_add = store.add_session_subscription

    def add(*args: Any, **kwargs: Any) -> bool:
        guarded.append(args[1])  # the serializable, retrying subscribe path
        return real_add(*args, **kwargs)

    monkeypatch.setattr(store, "add_session_subscription", add)

    def create(new_id: str) -> None:
        barrier.wait()
        try:
            _store_create(store, method, new_id, (watcher.id, None))
            outcomes.append("created")
        except SubscriptionLimitError:
            outcomes.append("full")

    threads = [threading.Thread(target=create, args=(i,)) for i in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == ["created", "full"]
    assert sorted(guarded) == sorted(ids)
    held = store.list_session_subscriptions(watcher.id, limit=10)
    assert len(held) == 1
    assert [i for i in ids if store.get_conversation(i) is not None] == held


@pytest.mark.parametrize("method", _STORE_METHODS)
async def test_atomic_subscribe_store_a_rejected_host_binding_leaves_nothing_behind(
    either_store: SqlAlchemyConversationStore, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores.conversation_store import sqlalchemy_store

    store = either_store
    watcher = store.create_conversation()
    new_id = uuid.uuid4().hex

    def refuse(*_args: Any) -> None:
        raise OmnigentError("host is going away", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(sqlalchemy_store, "lock_host_for_binding", refuse)

    with pytest.raises(OmnigentError):
        _store_create(store, method, new_id, (watcher.id, None))

    assert store.get_conversation(new_id) is None
    assert store.list_session_subscriptions(watcher.id, limit=10) == []


@pytest.mark.parametrize("method", _STORE_METHODS)
async def test_atomic_subscribe_store_a_full_subscriber_creates_nothing(
    either_store: SqlAlchemyConversationStore, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import SubscriptionLimitError, sqlalchemy_store

    store = either_store
    watcher = store.create_conversation()
    store.add_session_subscription(watcher.id, store.create_conversation().id)
    monkeypatch.setattr(sqlalchemy_store, "MAX_SUBSCRIPTIONS_PER_SESSION", 1)
    new_id = uuid.uuid4().hex

    with pytest.raises(SubscriptionLimitError):
        _store_create(store, method, new_id, (watcher.id, None))

    assert store.get_conversation(new_id) is None
    assert len(store.list_session_subscriptions(watcher.id, limit=10)) == 1


async def test_atomic_subscribe_needs_edit_access_to_the_subscriber(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from tests.server.integration.test_sessions_permissions import _create_session_as

    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    owner = await _create_session_as(auth_client, "", "alice@example.com", title="owner's")
    permissions.ensure_user("bob@example.com")
    permissions.grant("bob@example.com", owner["id"], LEVEL_READ)
    bob = {"X-Forwarded-Email": "bob@example.com"}

    def child(agent_id: str, **extra: Any) -> Any:
        return auth_client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "parent_session_id": owner["id"], **extra},
            headers=bob,
        )

    # Create-time authorization already needs edit on the parent, so read access is
    # refused with or without subscribe; the subscription check agrees with it.
    read_only = await child(owner["agent_id"], subscribe=True)
    permissions.grant("bob@example.com", owner["id"], LEVEL_EDIT)
    editor = await child(owner["agent_id"], subscribe=True, subscribe_quiet_seconds=3)

    assert read_only.status_code == 403, read_only.text
    assert editor.status_code == 201, editor.text
    assert [
        (s.target_id, s.quiet_seconds)
        for s in store.list_session_subscription_settings(owner["id"])
    ] == [(editor.json()["id"], 3)]


async def test_atomic_subscribe_tells_the_subscriber_when_a_host_refuses_the_launch(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: Any,
    runner: _Runner,
) -> None:
    from tests.server.conftest import _app_client
    from tests.server.integration.test_session_host_launch import (
        _connect_host,
        _host_app,
        _serve_one_launch,
    )

    app = _host_app(db_uri, tmp_path)
    host_id = f"{10:032x}"
    comm = await _connect_host(app, host_id, name="mac")
    async with _app_client(app, mock_llm, tmp_path) as client:
        caller = await create_test_session(client, title="caller")
        responder = asyncio.create_task(_serve_one_launch(comm, launch_status="failed"))

        created = await _create_child(
            client,
            caller["agent_id"],
            parent_session_id=caller["id"],
            subscribe=True,
            title="child",
            host_id=host_id,
            workspace="/work/repo",
        )
        await responder
        await _settle()

    assert created.status_code == 201, created.text
    assert runner.notices(caller["id"]) == [_failed_notice("child", created.json()["id"])]


@pytest.mark.parametrize(
    "origin",
    [
        "host_launch_failed",
        "native_terminal_boot_failed",
        "startup_input_failed",
        "host_session_recovery",
    ],
)
async def test_atomic_subscribe_server_published_failures_reach_the_subscriber(
    client: httpx.AsyncClient, runner: _Runner, origin: str
) -> None:
    caller = await create_test_session(client, title="caller")
    created = await _create_child(
        client, caller["agent_id"], parent_session_id=caller["id"], subscribe=True, title="child"
    )
    child = created.json()["id"]

    orchestration_helpers()._publish_status(child, "failed", failure_origin=origin)
    await _settle()

    assert runner.notices(caller["id"]) == [_failed_notice("child", child)]


async def test_atomic_subscribe_telemetry_records_the_new_subscription(
    client: httpx.AsyncClient,
) -> None:
    from omnigent.server import session_wait_telemetry

    caller = await create_test_session(client, title="caller")

    with patch.object(session_wait_telemetry, "on_subscription_added") as recorded:
        created = await _create_child(
            client, caller["agent_id"], parent_session_id=caller["id"], subscribe=True
        )

    assert created.status_code == 201, created.text
    assert recorded.call_count == 1
    assert recorded.call_args.args[1:] == (caller["id"], created.json()["id"])


async def test_atomic_subscribe_is_declared_on_the_public_tool() -> None:
    from omnigent.tools.builtins.spawn import SysSessionCreateTool

    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]

    assert properties["subscribe"]["type"] == "boolean"
    assert properties["subscribe_quiet_seconds"]["type"] == "integer"


async def _call_create(client: httpx.AsyncClient, caller: str, **args: Any) -> Any:
    return json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(args),
            server_client=client,
            conversation_id=caller,
        )
    )


async def test_atomic_subscribe_tool_subscribes_a_child_before_anything_runs(
    client: httpx.AsyncClient,
) -> None:
    caller = await create_test_session(client, title="caller")

    output = await _call_create(
        client,
        caller["id"],
        agent_id=caller["agent_id"],
        subscribe=True,
        subscribe_quiet_seconds=12,
    )

    listed = (await client.get(f"/v1/sessions/{caller['id']}/subscriptions")).json()
    assert listed["data"] == [
        {
            "subscriber_id": caller["id"],
            "session_id": output["conversation_id"],
            "quiet_seconds": 12,
        }
    ]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"subscribe": "yes"}, "subscribe must be a boolean"),
        ({"subscribe_quiet_seconds": 5}, "subscribe_quiet_seconds requires subscribe=true"),
        (
            {"subscribe": True, "subscribe_quiet_seconds": "5"},
            "subscribe_quiet_seconds must be an integer",
        ),
        (
            {"subscribe": True, "subscribe_quiet_seconds": True},
            "subscribe_quiet_seconds must be an integer",
        ),
    ],
)
async def test_atomic_subscribe_tool_rejects_bad_arguments_before_creating(
    client: httpx.AsyncClient, extra: dict[str, Any], message: str
) -> None:
    caller = await create_test_session(client)
    before = await _sessions(client)

    output = await _call_create(client, caller["id"], agent_id=caller["agent_id"], **extra)

    assert output == {"error": message}
    assert await _sessions(client) == before


async def test_atomic_subscribe_tool_subscribes_a_config_path_child(
    client: httpx.AsyncClient, runner: _Runner, tmp_path: Path
) -> None:
    from tests.server.helpers import build_agent_bundle

    caller = await create_test_session(client, title="caller")
    (tmp_path / "helper.tar.gz").write_bytes(build_agent_bundle(name="helper"))

    output = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "config_path": "helper.tar.gz",
                    "subscribe": True,
                    "subscribe_quiet_seconds": 20,
                    "title": "helper",
                }
            ),
            server_client=client,
            conversation_id=caller["id"],
            runner_workspace=tmp_path,
        )
    )

    assert "conversation_id" in output, output
    child = output["conversation_id"]
    listed = (await client.get(f"/v1/sessions/{caller['id']}/subscriptions")).json()
    assert listed["data"] == [
        {"subscriber_id": caller["id"], "session_id": child, "quiet_seconds": 20}
    ]
    orchestration_helpers()._publish_status(child, "failed", failure_origin="host_launch_failed")
    await _settle()
    assert runner.notices(caller["id"]) == [_failed_notice("helper", child)]


async def test_atomic_subscribe_orchestrated_session_subscribes_its_source(
    auth_client: httpx.AsyncClient,
    auth_app: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_attribution import _bind_runner
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
    from tests.server.integration.test_sessions_permissions import (
        _create_session_as,
        _register_online_host,
    )

    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    monkeypatch.setenv("OMNIGENT_FEATURES", "")
    source = await _create_session_as(auth_client, "", "alice")
    auth_client.headers.update(
        {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    )
    captured = _stub_late_runner_bind(monkeypatch)
    host_id = "b" * 32
    _register_online_host(auth_app, host_id, "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(source["id"], host_id, workspace="/tmp")
    monkeypatch.setattr(auth_app.state.host_registry, "send_text", _answer_workspace_and_launch)

    output = await _call_create(
        auth_client,
        source["id"],
        agent_id=source["agent_id"],
        placement="same_host",
        subscribe=True,
        subscribe_quiet_seconds=11,
        title="worker",
    )

    worker = output["conversation_id"]
    created = store.get_conversation(worker)
    assert created is not None and created.parent_conversation_id is None
    watched = store.list_session_subscription_settings(source["id"])
    assert [(s.target_id, s.quiet_seconds) for s in watched] == [(worker, 11)]
    orchestration_helpers()._publish_status(worker, "failed", failure_origin="host_launch_failed")
    await _settle()
    assert _failed_notice("worker", worker) in json.dumps(captured)


def _cloud_pair(db_uri: str) -> tuple[SqlAlchemyConversationStore, Any, Any]:
    """A subscribed claude-cloud parent and a claude-cloud child, both truly bound to it."""
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="parent", harness_override=_CLOUD)
    child = store.create_conversation(title="cloud", harness_override=_CLOUD)
    store.add_session_subscription(parent.id, child.id)
    for session in (parent, child):
        row = store.get_conversation(session.id)
        assert orchestration._native_pane_harness(row) == _CLOUD
        assert not is_native_harness(_CLOUD)
    return store, parent, child


@pytest.mark.parametrize(
    ("terminal", "status", "outcome"),
    [
        ("completed", "idle", "completed"),
        ("cancelled", "idle", "cancelled"),
        ("failed", "failed", "failed"),
    ],
)
async def test_cloud_turn_ends_reach_a_subscribed_idle_parent(
    client: httpx.AsyncClient,
    runner: _Runner,
    db_uri: str,
    terminal: str,
    status: str,
    outcome: str,
) -> None:
    store, parent, child = _cloud_pair(db_uri)
    release = asyncio.Event()
    release.set()
    events = [
        {"type": "response.in_progress", "response": {"id": "turn-1"}},
        {"type": f"response.{terminal}", "response": {"id": "turn-1"}},
        {"type": "session.status", "status": status},
    ]

    await orchestration._relay_runner_stream_once(
        child.id, _ScriptedRunnerClient(release, events), store
    )
    await _settle()

    assert runner.notices(parent.id) == [
        session_subscriptions.turn_notice("cloud", child.id, outcome)
    ]


async def test_cloud_setup_failure_reaches_a_subscribed_cloud_parent_through_the_real_launch(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: Any,
    runner: _Runner,
) -> None:
    from tests.server.conftest import _app_client
    from tests.server.integration.test_session_host_launch import (
        _connect_host,
        _host_app,
        _serve_one_launch,
    )

    app = _host_app(db_uri, tmp_path)
    host_id = f"{11:032x}"
    comm = await _connect_host(app, host_id, name="cloud-bridge")
    cloud_agent = {"type": "omnigent", "config": {"harness": _CLOUD}}
    async with _app_client(app, mock_llm, tmp_path) as client:
        caller = await create_test_session(client, title="caller", executor=cloud_agent)
        assert caller["harness"] == canonicalize_harness(_CLOUD)
        responder = asyncio.create_task(_serve_one_launch(comm, launch_status="failed"))
        created = await _create_child(
            client,
            caller["agent_id"],
            parent_session_id=caller["id"],
            subscribe=True,
            title="cloud-child",
            host_id=host_id,
            workspace="/work/repo",
        )
        await responder
        await _settle()
        child = (await client.get(f"/v1/sessions/{created.json()['id']}")).json()

    assert child["harness"] == canonicalize_harness(_CLOUD)
    assert not is_native_harness(child["harness"])
    assert runner.notices(caller["id"]) == [_failed_notice("cloud-child", child["id"])]


async def _post_bundle(client: httpx.AsyncClient, metadata: dict[str, Any], **headers: str) -> Any:
    from tests.server.helpers import build_agent_bundle

    return await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps(metadata)},
        files={"bundle": ("a.tar.gz", build_agent_bundle(name="bundled"), "application/gzip")},
        headers=headers or None,
    )


async def test_atomic_subscribe_a_refused_bundled_launch_tells_the_subscriber_once(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: Any,
    runner: _Runner,
) -> None:
    from tests.server.conftest import _app_client
    from tests.server.integration.test_session_host_launch import (
        _connect_host,
        _host_app,
        _serve_one_launch,
    )

    app = _host_app(db_uri, tmp_path)
    host_id = f"{12:032x}"
    comm = await _connect_host(app, host_id, name="mac")
    async with _app_client(app, mock_llm, tmp_path) as client:
        caller = await create_test_session(client, title="caller")
        responder = asyncio.create_task(_serve_one_launch(comm, launch_status="failed"))
        created = await _post_bundle(
            client,
            {
                "parent_session_id": caller["id"],
                "subscribe": True,
                "title": "bundled",
                "host_id": host_id,
                "workspace": "/work/repo",
            },
        )
        await responder
        await _settle()

    assert created.status_code == 201, created.text
    child = created.json()["session_id"]
    assert runner.notices(caller["id"]) == [_failed_notice("bundled", child)]


async def test_atomic_subscribe_a_bundled_create_needs_edit_access_to_the_subscriber(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    from tests.server.integration.test_sessions_permissions import _create_session_as

    permissions = SqlAlchemyPermissionStore(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    owner = await _create_session_as(auth_client, "", "alice@example.com", title="owner's")
    permissions.ensure_user("bob@example.com")
    permissions.grant("bob@example.com", owner["id"], LEVEL_READ)
    bob = {"X-Forwarded-Email": "bob@example.com"}

    plain = await _post_bundle(auth_client, {"parent_session_id": owner["id"]}, **bob)
    refused = await _post_bundle(
        auth_client, {"parent_session_id": owner["id"], "subscribe": True}, **bob
    )
    permissions.grant("bob@example.com", owner["id"], LEVEL_EDIT)
    editor = await _post_bundle(
        auth_client, {"parent_session_id": owner["id"], "subscribe": True}, **bob
    )

    assert plain.status_code == 201, plain.text
    assert refused.status_code == 403, refused.text
    assert editor.status_code == 201, editor.text
    watched = store.list_session_subscription_settings(owner["id"])
    assert [s.target_id for s in watched] == [editor.json()["session_id"]]


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        ({"subscribe": True}, "subscribe needs parent_session_id"),
        (
            {"subscribe": True, "subscribe_quiet_seconds": -1},
            "greater than or equal to 0",
        ),
        (
            {"subscribe": True, "subscribe_quiet_seconds": 10**9},
            "less than or equal to 86400",
        ),
        ({"subscribe_quiet_seconds": 5}, "subscribe_quiet_seconds requires subscribe=true"),
    ],
)
async def test_atomic_subscribe_a_bundled_create_validates_its_subscription_fields(
    client: httpx.AsyncClient, metadata: dict[str, Any], reason: str
) -> None:
    caller = await create_test_session(client)
    before = await _sessions(client)
    body = {**metadata}
    if "subscribe" in metadata and metadata.get("subscribe_quiet_seconds") is not None:
        body["parent_session_id"] = caller["id"]

    refused = await _post_bundle(client, body)

    assert refused.status_code in (400, 422), refused.text
    assert reason in refused.text
    assert await _sessions(client) == before


async def test_atomic_subscribe_a_bundled_full_subscriber_found_at_insert_time_rolls_back(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.conversation_store import SubscriptionLimitError

    caller = await create_test_session(client)
    before = await _sessions(client)

    def full(*_args: Any, **_kwargs: Any) -> Any:
        raise SubscriptionLimitError()

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_session_with_agent", full)

    refused = await _post_bundle(client, {"parent_session_id": caller["id"], "subscribe": True})

    assert refused.status_code == 409, refused.text
    assert "already watches" in refused.text
    assert await _sessions(client) == before


async def test_atomic_subscribe_a_bundled_create_records_wait_telemetry(
    client: httpx.AsyncClient,
) -> None:
    from omnigent.server import session_wait_telemetry

    caller = await create_test_session(client)

    with patch.object(session_wait_telemetry, "on_subscription_added") as recorded:
        created = await _post_bundle(
            client, {"parent_session_id": caller["id"], "subscribe": True}
        )

    assert created.status_code == 201, created.text
    assert recorded.call_count == 1
    assert recorded.call_args.args[1:] == (caller["id"], created.json()["session_id"])


@pytest.mark.parametrize("bundled", [False, True])
async def test_atomic_subscribe_a_late_full_subscriber_removes_the_new_worktree(
    register_worktree_host: Any,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    bundled: bool,
) -> None:
    from omnigent.stores.conversation_store import SubscriptionLimitError
    from tests.server.helpers import create_test_agent
    from tests.server.integration.test_session_worktree_create import _HOST_ID, _SOURCE_REPO

    cap = register_worktree_host()
    caller = await create_test_session(client, title="caller")
    agent = await create_test_agent(client, name="wt-subscribe-agent")
    before = await _sessions(client)

    def full(*_args: Any, **_kwargs: Any) -> Any:
        raise SubscriptionLimitError()

    method = "create_session_with_agent" if bundled else "create_conversation"
    monkeypatch.setattr(SqlAlchemyConversationStore, method, full)
    placement = {"host_id": _HOST_ID, "workspace": _SOURCE_REPO}

    async def create(git: dict[str, Any]) -> Any:
        if bundled:
            return await _post_bundle(
                client,
                {**placement, "git": git, "parent_session_id": caller["id"], "subscribe": True},
            )
        return await _create_child(
            client,
            agent["id"],
            **placement,
            git=git,
            created_by_session_id=caller["id"],
            subscribe=True,
        )

    refused = await create({"branch_name": "feature/subscribed"})
    assert refused.status_code == 409, refused.text
    assert len(cap.create) == 1 and len(cap.remove) == 1, (cap.create, cap.remove)
    assert cap.remove[0].branch == "feature/subscribed" and cap.remove[0].delete_branch is True

    cap.remove.clear()
    existing = await create({"branch_name": "feature/existing", "existing_worktree": True})
    assert existing.status_code == 409, existing.text
    assert cap.remove == [], "the user's own worktree must survive"
    assert await _sessions(client) == before


async def test_cloud_managed_provisioning_failure_reaches_a_subscribed_cloud_parent(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    from omnigent.server.routes._sessions import helpers

    _store, parent, child = _cloud_pair(db_uri)

    helpers._publish_sandbox_status(child.id, "failed", "provisioning failed")
    await _settle()

    assert runner.notices(parent.id) == [_failed_notice("cloud", child.id)]


async def test_atomic_subscribe_tool_text_does_not_limit_subscribe_to_agent_id() -> None:
    from omnigent.tools.builtins.spawn import SysSessionCreateTool

    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]

    assert "agent_id only" not in properties["subscribe"]["description"]


_AGY = {"type": "omnigent", "config": {"harness": "antigravity-native"}}


@pytest.mark.parametrize("atomic", [False, True], ids=["subscribe", "subscribe_on_create"])
async def test_session_subscribe_hears_an_agy_turn_with_no_new_reply_once(
    client: httpx.AsyncClient, runner: _Runner, atomic: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's own steps drive the edges, as they do from a runner on any host."""
    watcher = await create_test_session(client, title="watcher", executor=_AGY)
    if atomic:
        created = await _create_child(
            client, watcher["agent_id"], parent_session_id=watcher["id"], subscribe=True
        )
        assert created.status_code in (200, 201), created.text
        worker = created.json()["id"]
    else:
        worker = (await create_test_session(client, executor=_AGY))["id"]
        await _subscribe(client, watcher["id"], worker)
    fixtures = Path(__file__).parents[2] / "fixtures" / "antigravity" / "steps"
    user, reply = (
        json.loads((fixtures / f"{name}.json").read_text())
        for name in ("user_input", "stream_planner_text_done")
    )
    second_user = copy.deepcopy(user)
    second_user["metadata"]["executionId"] = "second-turn"
    # Model lookup calls agy's own RPC port, which no test runs.
    monkeypatch.setattr(reader, "_maybe_emit_model_change", _nothing)
    state = reader._ReaderState(seen=set(), interacted=set())

    async def step(raw: dict[str, Any]) -> None:
        await reader._process_committed_step(
            raw,
            client=client,
            session_id=worker,
            cascade_id="cascade",
            state=state,
            on_pending_interaction=_nothing,
        )
        await _settle()

    await step(user)
    await step(reply)
    assert len(runner.notices(watcher["id"])) == 1
    await _finish_turns(client, watcher["id"])

    # Neither later turn adds a reply, so the idle backstop closes each. Two in a
    # row: without the turn named, both would dedupe on the first turn's reply.
    third_user = copy.deepcopy(user)
    third_user["metadata"]["executionId"] = "third-turn"
    for notices, next_user in ((2, second_user), (3, third_user)):
        await step(next_user)
        for _ in range(2):
            state.turn_active = True  # the first post's response was lost
            await reader._close_stranded_turn(
                client=client, session_id=worker, cascade_id="cascade", state=state
            )
            await _settle()
        assert len(runner.notices(watcher["id"])) == notices
        await _finish_turns(client, watcher["id"])


async def test_session_subscribe_hears_the_final_idle_after_a_mid_work_close(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two closes in one user turn carry their own response ids, so neither dedupes (#3611)."""
    watcher = await create_test_session(client, title="watcher", executor=_AGY)
    worker = (await create_test_session(client, executor=_AGY))["id"]
    await _subscribe(client, watcher["id"], worker)
    fixtures = Path(__file__).parents[2] / "fixtures" / "antigravity" / "steps"
    user, tool, reply = (
        json.loads((fixtures / f"{name}.json").read_text())
        for name in ("user_input", "stream_run_command_done", "stream_planner_text_done")
    )
    final = copy.deepcopy(reply)
    for index, raw in ((2, reply), (3, tool), (4, final)):
        raw["metadata"]["sourceTrajectoryStepInfo"]["stepIndex"] = index
    monkeypatch.setattr(reader, "_maybe_emit_model_change", _nothing)
    state = reader._ReaderState(seen=set(), interacted=set())

    async def step(raw: dict[str, Any]) -> None:
        await reader._process_committed_step(
            raw,
            client=client,
            session_id=worker,
            cascade_id="cascade",
            state=state,
            on_pending_interaction=_nothing,
        )
        await _settle()

    await step(user)
    await step(reply)
    assert len(runner.notices(watcher["id"])) == 1
    await _finish_turns(client, watcher["id"])

    await step(tool)
    await step(final)
    assert len(runner.notices(watcher["id"])) == 2


async def _nothing(*_args: Any, **_kwargs: Any) -> None:
    return None
