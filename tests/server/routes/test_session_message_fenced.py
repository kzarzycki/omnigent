"""A peer message to a session the burn-rate circuit breaker fenced waits for the fence."""

from __future__ import annotations

import time
from collections.abc import Iterator

import httpx
import pytest
from starlette.datastructures import Headers

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server import idle_queue
from omnigent.server.burn_rate_config import burn_rate_setting
from omnigent.server.circuit_breaker import (
    FENCE_LABEL_KEY,
    CircuitBreaker,
    Fence,
    set_circuit_breaker,
)
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import INTENTIONALLY_STOPPED_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_session
from tests.server.routes.test_session_message_queue_on_idle import (
    _NATIVE,
    _Runner,
    _send,
    _settle,
    _status,
    runner,  # noqa: F401 - fixture
)
from tests.server.test_circuit_breaker import FakeActions

pytestmark = pytest.mark.asyncio


@pytest.fixture
def breaker(db_uri: str) -> Iterator[CircuitBreaker]:
    installed = CircuitBreaker(
        burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}}),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        actions=FakeActions(),
        harness_resolver=lambda _conv: "claude-native",
    )
    set_circuit_breaker(installed)
    yield installed
    set_circuit_breaker(None)


_RUNNER_TOKEN = "fenced-message-test-runner-token"


@pytest.fixture
def client(auth_client: httpx.AsyncClient) -> httpx.AsyncClient:
    """The owner's client: a peer message needs a permission store and an owner."""
    auth_client.headers["X-Forwarded-Email"] = "alice@example.com"
    return auth_client


async def _session(client: httpx.AsyncClient) -> str:
    return (await create_test_session(client, title="parent", executor=_NATIVE))["id"]


async def _worker(client: httpx.AsyncClient, db_uri: str) -> str:
    """A session bound to the runner whose token peer messages carry."""
    session_id = await _session(client)
    SqlAlchemyConversationStore(db_uri).set_runner_id(
        session_id, token_bound_runner_id(_RUNNER_TOKEN)
    )
    return session_id


def _fence(
    breaker: CircuitBreaker, db_uri: str, session_id: str, *, seconds: float = 3600.0
) -> None:
    fence = Fence(session_id, "session", "usd", 1.0, time.time() + seconds, 9.0, 5.0, 600.0)
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {FENCE_LABEL_KEY: fence.to_label()})
    breaker._clean_roots.discard(session_id)  # drop an earlier "not fenced" answer


async def _peer_send(
    client: httpx.AsyncClient, source: str, target: str, text: str
) -> httpx.Response:
    response = await client.post(
        f"/v1/sessions/{target}/events",
        headers={
            ORCHESTRATION_SOURCE_HEADER: source,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        },
        json={"type": "session_message", "data": {"message": text}},
    )
    await _settle()
    return response


def _relayed(source: str, text: str) -> str:
    return f"[Message from session {source}]\n{text}"


async def test_a_peer_message_to_a_fenced_session_is_held_until_it_is_resumed(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
) -> None:
    worker, parent = await _worker(client, db_uri), await _session(client)
    _fence(breaker, db_uri, parent)

    response = await _peer_send(client, worker, parent, "done")

    assert response.status_code == 202, response.text
    assert response.json()["held"] is True
    assert runner.texts(parent) == []
    # A person's (or the session's own) message is still refused.
    refused = await _send(client, parent, "keep going")
    assert refused.status_code == 409, refused.text

    await breaker.resume(parent)
    await _settle()

    assert runner.texts(parent) == [_relayed(worker, "done")]


async def test_held_peer_messages_drain_in_order_when_the_fence_expires(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
) -> None:
    worker, parent = await _worker(client, db_uri), await _session(client)
    _fence(breaker, db_uri, parent, seconds=1.0)
    await _peer_send(client, worker, parent, "one")
    await _peer_send(client, worker, parent, "two")
    assert runner.texts(parent) == []

    def delivered() -> bool:
        return runner.texts(parent) != []

    await poll_until_async(delivered, timeout_s=10.0)
    await _status(client, parent, "running", "t1")
    await _status(client, parent, "idle", "t1")

    assert runner.texts(parent) == [_relayed(worker, "one"), _relayed(worker, "two")]


async def test_a_restart_keeps_a_fenced_message_held(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
) -> None:
    worker, parent = await _worker(client, db_uri), await _session(client)
    _fence(breaker, db_uri, parent)
    await _peer_send(client, worker, parent, "done")
    sessions_facade._session_status_cache.pop(parent, None)
    idle_queue._may_hold.clear()
    idle_queue._fence_wakes.clear()

    await idle_queue.resume_after_restart()
    await _settle()
    assert runner.texts(parent) == []

    await breaker.resume(parent)
    await _settle()

    assert runner.texts(parent) == [_relayed(worker, "done")]


async def test_a_message_held_for_a_busy_session_survives_a_fence(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
) -> None:
    parent = await _session(client)
    await _status(client, parent, "running", "t1")
    await _send(client, parent, "wake", delivery="queue_on_idle")
    _fence(breaker, db_uri, parent)

    await _status(client, parent, "idle", "t1")
    assert runner.texts(parent) == []

    await breaker.resume(parent)
    await _settle()

    assert runner.texts(parent) == ["wake"]


async def test_a_fence_set_during_the_hand_over_keeps_the_message(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = await _session(client)
    await _status(client, parent, "running", "t1")
    await _send(client, parent, "wake", delivery="queue_on_idle")
    real = breaker.fence_for
    calls = 0

    def fence_after_the_drain_looked(conv):
        nonlocal calls
        calls += 1
        fence = real(conv)
        if calls == 1:
            _fence(breaker, db_uri, parent)
        return fence

    monkeypatch.setattr(breaker, "fence_for", fence_after_the_drain_looked)
    await _status(client, parent, "idle", "t1")
    assert calls > 1
    assert runner.texts(parent) == []

    await breaker.resume(parent)
    await _settle()

    assert runner.texts(parent) == ["wake"]


async def test_a_held_message_keeps_its_forwarding_limits(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    db_uri: str,
) -> None:
    parent = await _session(client)
    await _status(client, parent, "running", "t1")
    store = SqlAlchemyConversationStore(db_uri)
    event = SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "x"}]}
    )

    saved = await idle_queue.hold(
        store,
        parent,
        event,
        user_id=None,
        headers=Headers(),
        factory_level_cap=2,
        factory_source_session_id=parent,
    )
    await _settle()

    context = idle_queue.startup_input_context(None, saved)
    assert context.factory_level_cap == 2
    assert context.factory_source_session_id == parent


async def test_a_held_message_leaves_a_stopped_session_stopped(
    client: httpx.AsyncClient,
    runner: _Runner,  # noqa: F811
    breaker: CircuitBreaker,
    db_uri: str,
) -> None:
    worker, parent = await _worker(client, db_uri), await _session(client)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(parent, {INTENTIONALLY_STOPPED_LABEL_KEY: "1"})
    _fence(breaker, db_uri, parent)

    await _peer_send(client, worker, parent, "done")

    assert INTENTIONALLY_STOPPED_LABEL_KEY in store.get_conversation(parent).labels
