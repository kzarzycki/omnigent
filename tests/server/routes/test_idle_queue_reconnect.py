"""A held message whose retries ran out is delivered when its runner or host reconnects."""

from __future__ import annotations

import asyncio
import json
import types
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

import omnigent.server.app as app_module
from omnigent.runner.routing import RoutedRunner, RunnerRouter
from omnigent.runtime import pending_inputs
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import idle_queue
from omnigent.server.routes import host_tunnel
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.schemas import ErrorDetail
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from tests.server.routes.test_session_message_queue_on_idle import (
    _echo,
    _restart,
    _send,
    _settle,
    _status,
    _worker,
)

pytestmark = pytest.mark.asyncio

_RUNNER_ID = "runner_reconnect"
_HOST_ID = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret
_Hook = Callable[[], Awaitable[None]]


@pytest.fixture
def callbacks(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Capture the real connect hooks of the app built next."""
    captured: dict[str, Any] = {}

    def capturing(real: Callable[..., Any]) -> Callable[..., Any]:
        def create(*args: Any, **kwargs: Any) -> Any:
            captured.update(kwargs)
            return real(*args, **kwargs)

        return create

    monkeypatch.setattr(
        app_module,
        "create_runner_tunnel_router",
        capturing(app_module.create_runner_tunnel_router),
    )
    monkeypatch.setattr(
        host_tunnel, "create_host_tunnel_router", capturing(host_tunnel.create_host_tunnel_router)
    )
    return captured


@pytest.fixture
def app(callbacks: dict[str, Any], runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """The shared server app plus a host store, which the host connect hook needs."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return app_module.create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        host_store=HostStore(db_uri),
    )


class _Runner:
    """A runner that is unreachable until ``online`` is set."""

    def __init__(self) -> None:
        self.online = False
        self.delivered: list[str] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            body = json.loads(request.content)
            if body.get("type") == "message":
                self.delivered.append(body["content"][0]["text"])
        return httpx.Response(200, json={"queued": False})


@pytest.fixture
async def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runner]:
    fake = _Runner()

    async def get_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient | None:
        return fake.client if fake.online else None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    # An unreachable runner fails a send at once, not after the connect graces.
    monkeypatch.setattr(sessions_facade, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0.0)
    monkeypatch.setattr(sessions_facade, "_HOST_RECONNECT_GRACE_S", 0.0)
    async with fake.client:
        yield fake


@pytest.fixture
def hooks(
    callbacks: dict[str, Any], app: FastAPI, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> dict[str, _Hook]:
    """Run the server's own connect hooks, with the tunnel and session init stood in."""
    connection = types.SimpleNamespace(generation=1, connected_at=0.0)
    # The stand-in runner has no status stream to relay.
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay", lambda *a, **k: None)

    async def relay_ready(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", relay_ready)
    monkeypatch.setattr(sessions_facade, "prefetch_session_routing_catalogs", lambda *a, **k: None)
    initializer = app.state.runner_session_initializer
    monkeypatch.setattr(initializer, "require_generation", lambda *a, **k: None)

    async def initialize(*_args: Any, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(200, request=httpx.Request("POST", "http://runner"))

    monkeypatch.setattr(initializer, "initialize", initialize)
    monkeypatch.setattr(
        RunnerRouter,
        "client_for_session_resources",
        lambda *a, **k: RoutedRunner(runner_id=_RUNNER_ID, client=runner.client),
    )

    real_get = app.state.tunnel_registry.get
    hook_tasks: set[asyncio.Task[Any]] = set()

    def get_tunnel(runner_id: str) -> Any:
        """Show the stand-in tunnel to the hook alone, never to a delivery."""
        try:
            task = asyncio.current_task()
        except RuntimeError:  # asked from a worker thread
            task = None
        return connection if task in hook_tasks else real_get(runner_id)

    monkeypatch.setattr(app.state.tunnel_registry, "get", get_tunnel)

    async def on_runner() -> None:
        runner.online = True
        task = asyncio.current_task()
        assert task is not None
        hook_tasks.add(task)
        try:
            await callbacks["on_runner_connect"](_RUNNER_ID, connection)
        finally:
            hook_tasks.discard(task)

    async def on_host() -> None:
        runner.online = True
        await callbacks["on_host_connect"](_HOST_ID, None)

    return {"runner": on_runner, "host": on_host}


async def _bound_worker(client: httpx.AsyncClient, db_uri: str) -> str:
    worker = await _worker(client)
    HostStore(db_uri).upsert_on_connect(_HOST_ID, "laptop", "local")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(worker, _HOST_ID, workspace="/tmp/work")
    store.set_runner_id(worker, _RUNNER_ID)
    await _status(client, worker, "running", "t1")
    for text in ("first", "second"):
        assert (await _send(client, worker, text, delivery="queue_on_idle")).json()["held"]
    return worker


async def _run_out_of_retries(worker: str, db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """End the turn with the runner unreachable and fire every retry."""
    timers: list[tuple[float, Callable[[], None]]] = []
    monkeypatch.setattr(idle_queue, "_later", lambda delay, call: timers.append((delay, call)))
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.get_conversation(worker)
    assert conv is not None
    await sessions_facade._mark_runner_sessions_offline(
        [conv], ErrorDetail(code="runner_disconnected", message="runner disconnected"), store
    )
    await _settle()
    fired = 0
    while retries := [timer for timer in timers if timer[0] <= idle_queue._MAX_RETRY_DELAY_S]:
        timers.remove(retries[0])
        retries[0][1]()
        await _settle()
        fired += 1
    assert fired >= idle_queue._MAX_RETRIES
    assert worker not in idle_queue._retries  # given up: nothing else will try


@pytest.mark.parametrize("reconnected", ["runner", "host"])
async def test_a_reconnect_delivers_a_message_whose_retries_ran_out(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    reconnected: str,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)
    assert runner.delivered == []

    await hooks[reconnected]()
    await _settle()

    assert runner.delivered == ["first"]
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.delivered == ["first", "second"]


async def test_host_and_runner_reconnecting_together_deliver_once(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)

    await asyncio.gather(hooks["host"](), hooks["runner"]())
    await _settle()

    assert runner.delivered == ["first"]


@pytest.mark.parametrize("reconnected", ["runner", "host"])
async def test_a_reconnect_does_not_send_into_a_running_turn(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    reconnected: str,
) -> None:
    await _bound_worker(client, db_uri)

    await hooks[reconnected]()
    await _settle()

    assert runner.delivered == []


@pytest.mark.parametrize("reconnected", ["runner", "host"])
async def test_a_reconnect_after_a_restart_respects_a_quiet_pane(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    reconnected: str,
) -> None:
    worker = await _bound_worker(client, db_uri)
    runner.online = True
    await _status(client, worker, "idle", "t1", confirmed=False)
    _restart()  # and the reconnect arrives before the queue has resumed

    await hooks[reconnected]()
    await _settle()

    assert runner.delivered == []


@pytest.mark.parametrize("reconnected", ["runner", "host"])
async def test_a_reconnect_reaches_past_the_first_page_of_labelled_sessions(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, Callable[[], Awaitable[None]]],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    reconnected: str,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    sorting_first = 0
    while sorting_first < 200:
        other = store.create_conversation().id
        store.set_labels(other, {idle_queue.QUEUE_LABEL: "1"})
        sorting_first += other < worker

    await hooks[reconnected]()
    await _settle()

    assert runner.delivered == ["first"]


async def test_a_host_reconnect_notifies_only_its_labelled_sessions(
    client: httpx.AsyncClient,
    hooks: dict[str, Callable[[], Awaitable[None]]],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    elsewhere = store.create_conversation().id
    store.set_labels(elsewhere, {idle_queue.QUEUE_LABEL: "1"})
    notified: list[str] = []
    monkeypatch.setattr(idle_queue, "notify_idle", notified.append)
    monkeypatch.setattr(idle_queue, "_may_hold", {worker, elsewhere})

    await hooks["host"]()

    assert notified == [worker]


async def test_a_reconnect_skips_a_session_holding_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[object] = []
    monkeypatch.setattr(idle_queue, "_spawn", spawned.append)

    idle_queue.notify_reconnected([types.SimpleNamespace(id="conv_1", labels={})])  # type: ignore[list-item]

    assert spawned == []


@pytest.mark.parametrize("reconnected", ["runner", "host"])
async def test_after_delivery_the_label_is_removed_and_reconnect_reads_no_session(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    reconnected: str,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)

    await hooks[reconnected]()
    await _settle()
    await _echo(client, worker, "first", "echo-1")
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    await _echo(client, worker, "second", "echo-2")
    await _status(client, worker, "running", "t3")
    await _status(client, worker, "idle", "t3")
    assert runner.delivered == ["first", "second"]

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.get_conversation(worker)
    assert conv is not None
    assert idle_queue.QUEUE_LABEL not in conv.labels
    assert idle_queue.STATE_LABEL not in conv.labels
    assert idle_queue._labelled_ids(store) == []

    read_batches: list[list[str]] = []
    assert idle_queue._store is not None
    real_get_conversations = idle_queue._store.get_conversations

    def spy_get_conversations(ids: list[str], **kwargs: Any) -> Any:
        read_batches.append(list(ids))
        return real_get_conversations(ids, **kwargs)

    spawned: list[object] = []
    monkeypatch.setattr(idle_queue._store, "get_conversations", spy_get_conversations)
    monkeypatch.setattr(idle_queue, "_spawn", spawned.append)

    await hooks["host"]()
    await idle_queue.resume_after_restart()

    assert read_batches == []

    await hooks["runner"]()

    assert spawned == []


async def test_a_late_persist_after_delivery_does_not_restore_the_queue_label(
    client: httpx.AsyncClient,
    runner: _Runner,
    hooks: dict[str, _Hook],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = await _bound_worker(client, db_uri)
    await _run_out_of_retries(worker, db_uri, monkeypatch)

    await hooks["host"]()
    await _settle()
    await _echo(client, worker, "first", "echo-1")
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    await _echo(client, worker, "second", "echo-2")
    await _status(client, worker, "running", "t3")
    await _status(client, worker, "idle", "t3")
    assert worker in idle_queue._consumed

    # Simulates a status-running persist task acquiring the lock after _stop_holding ran.
    await idle_queue._persist_locked(worker)

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.get_conversation(worker)
    assert conv is not None
    assert idle_queue.QUEUE_LABEL not in conv.labels
    assert idle_queue.STATE_LABEL not in conv.labels
    assert idle_queue._labelled_ids(store) == []


async def test_dropping_handed_over_messages_clears_the_queue_label(
    client: httpx.AsyncClient,
    runner: _Runner,
    db_uri: str,
) -> None:
    worker = await _bound_worker(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    held_items = await idle_queue._held(store, worker, status="in_progress")
    assert len(held_items) == 2
    assert store.transition_pending_input(
        worker, held_items[0].id, expected="in_progress", status="incomplete"
    )
    assert store.transition_pending_input(
        worker, held_items[1].id, expected="in_progress", status=None
    )

    await _status(client, worker, "idle", "t1")
    conv = store.get_conversation(worker)
    assert conv is not None
    assert idle_queue.QUEUE_LABEL in conv.labels

    pending_id = pending_inputs.make_pending_id(worker, held_items[0].id)
    await idle_queue.drop_handed_over(worker, [pending_id])
    await _settle()

    conv = store.get_conversation(worker)
    assert conv is not None
    assert idle_queue.QUEUE_LABEL not in conv.labels
    assert idle_queue.STATE_LABEL not in conv.labels
    assert idle_queue._labelled_ids(store) == []


async def test_stale_quiet_pane_on_non_idle_session_does_not_keep_the_queue_label(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    worker = await _worker(client)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(worker, {idle_queue.QUEUE_LABEL: "1"})
    await _status(client, worker, "failed", "t1")
    idle_queue._quiet[worker] = 1e18

    await idle_queue.drain(worker)

    conv = store.get_conversation(worker)
    assert conv is not None
    assert idle_queue.QUEUE_LABEL not in conv.labels
    assert idle_queue.STATE_LABEL not in conv.labels
    assert worker not in idle_queue._quiet
