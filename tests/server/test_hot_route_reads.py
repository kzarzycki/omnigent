"""What the hot session routes read: how often, and always from the current rows.

One request shares a statement or a connection between the reads it makes, and
keeps nothing for the next one. ``tests/db/test_bulk_read_postgres.py`` runs
these on PostgreSQL too. ``-s`` prints each route's statements, pool checkouts,
CPU and wall time; ``TRACE_SQL=1 TRACE_CHECKOUT=1`` also prints where they come from.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import SqlConversationMetadata
from omnigent.runtime import get_conversation_store, session_stream
from omnigent.runtime.policies.builder import _load_policy_tree
from omnigent.server.auth import LEVEL_EDIT
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.util.trailing_batch_throttle import TrailingBatchThrottle
from tests._helpers.hot_routes import (
    Route,
    cap_tool_calls,
    cold_caches,
    create_session,
    hot_client,
    hot_routes,
    mcp_call,
    measure_routes,
    policy_check,
    shortened,
    usage_report,
)

__all__ = ["cold_caches", "hot_client"]

pytestmark = pytest.mark.usefixtures("cold_caches")

_GUEST = "guest@example.test"
_GUEST_HEADERS = {"X-Forwarded-Email": _GUEST}
_LISTED_SESSIONS = 30

# Most SQL statements and pool checkouts per request. SQLite needs several
# statements where PostgreSQL reads rows, metadata, labels and agent in one.
_BUDGETS = {
    "postgresql": {
        "POST events (usage)": (4, 2),
        "POST events (usage growth)": (10, 7),
        "POST events (status)": (2, 2),
        "GET session": (3, 1),
        "POST mcp": (4, 4),
        "POST policies/evaluate": (3, 3),
        "GET sessions": (8, 1),
    },
    "sqlite": {
        "POST events (usage)": (6, 2),
        "POST events (usage growth)": (15, 7),
        "POST events (status)": (6, 2),
        "GET session": (6, 1),
        "POST mcp": (15, 4),
        "POST policies/evaluate": (11, 3),
        "GET sessions": (10, 1),
    },
}


@pytest.mark.asyncio
async def test_hot_routes_stay_within_their_database_budget(
    hot_client: httpx.AsyncClient, db_uri: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [await create_session(hot_client) for _ in range(_LISTED_SESSIONS)]
    store = SqlAlchemyConversationStore(db_uri)
    for sid in ids:
        store.set_labels(sid, {"team": "core", "omni_project": "bench"})
    await cap_tool_calls(hot_client, ids[0], 1_000_000)

    measured = await measure_routes(hot_client, db_uri, hot_routes(ids[0]))

    with capsys.disabled():
        for name, (cost, statements) in measured.items():
            print(f"\n{name:28s} {cost}", end="")
            if os.environ.get("TRACE_SQL"):
                print("".join(f"\n    {shortened(line)}" for line in statements), end="")
    budgets = _BUDGETS[db_uri.partition(":")[0].partition("+")[0]]
    over = {
        name: f"{cost}, budget {budgets[name]}"
        for name, (cost, _) in measured.items()
        if (cost.statements, cost.checkouts) > budgets[name] or cost.checkouts > budgets[name][1]
    }
    assert not over


def _guest_routes(session_id: str) -> list[Route]:
    routes = hot_routes(session_id)
    return [
        routes["POST events (usage)"],
        routes["GET session"],
        routes["POST mcp"],
        routes["POST policies/evaluate"],
    ]


@pytest.mark.asyncio
async def test_a_revoked_guest_is_refused_on_the_next_request(
    hot_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await create_session(hot_client)
    grants = SqlAlchemyPermissionStore(db_uri)
    grants.ensure_user(_GUEST)
    grants.grant(_GUEST, session_id, LEVEL_EDIT)

    async def _statuses(headers: dict[str, str] | None = None) -> list[int]:
        return [
            (
                await hot_client.request(route.method, route.url, json=route.body, headers=headers)
            ).status_code
            for route in _guest_routes(session_id)
        ]

    assert all(status < 300 for status in await _statuses(_GUEST_HEADERS))
    grants.revoke(_GUEST, session_id)
    assert await _statuses(_GUEST_HEADERS) == [404] * 4
    assert all(status < 300 for status in await _statuses())


@pytest.mark.asyncio
@pytest.mark.parametrize("route_for", [mcp_call, policy_check])
async def test_access_revoked_during_the_upload_is_refused(
    hot_client: httpx.AsyncClient, db_uri: str, route_for: Any
) -> None:
    """Session, grant and agent are read after the body, however slowly it arrives."""
    session_id = await create_session(hot_client)
    grants = SqlAlchemyPermissionStore(db_uri)
    grants.ensure_user(_GUEST)
    grants.grant(_GUEST, session_id, LEVEL_EDIT)
    route = route_for(session_id)
    payload = json.dumps(route.body).encode()

    async def _slow_body() -> AsyncIterator[bytes]:
        yield payload[:10]
        grants.revoke(_GUEST, session_id)
        yield payload[10:]

    response = await hot_client.request(
        route.method,
        route.url,
        content=_slow_body(),
        headers={**_GUEST_HEADERS, "content-type": "application/json"},
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_policy_decisions_count_every_call_and_see_other_writers(
    hot_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The limit holds across both routes, and a count raised elsewhere applies at once."""
    counted, raised = [await create_session(hot_client) for _ in range(2)]

    async def _allowed(route: Route) -> bool:
        body = (await hot_client.request(route.method, route.url, json=route.body)).json()
        return body.get("result") == "POLICY_ACTION_ALLOW" or (
            "jsonrpc" in body and "error" not in body
        )

    for session_id in (counted, raised):
        await cap_tool_calls(hot_client, session_id, 3)
    calls = [policy_check(counted), mcp_call(counted), policy_check(counted)]
    assert [await _allowed(route) for route in calls] == [True] * 3
    assert not await _allowed(policy_check(counted))
    assert not await _allowed(mcp_call(counted))

    assert await _allowed(policy_check(raised))
    other_replica = SqlAlchemyConversationStore(db_uri)
    row = other_replica.get_conversation(raised, use_cache=False)
    assert row is not None
    [count_key] = row.session_state
    other_replica.set_session_state(raised, {count_key: 3})
    assert not await _allowed(policy_check(raised))
    assert not await _allowed(mcp_call(raised))


@pytest.mark.asyncio
async def test_usage_events_publish_the_tree_as_it_is_now(
    hot_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A busy tree shares roll-ups; with no gap between them, every report gets its own.
    monkeypatch.setattr(
        "omnigent.server.routes._sessions.orchestration._SUBTREE_USAGE_ROLLUPS",
        TrailingBatchThrottle(min_interval_s=0.0, duration_multiple=0.0, max_interval_s=0.0),
    )
    session_id = await create_session(hot_client)
    store = SqlAlchemyConversationStore(db_uri)
    published: list[float | None] = []
    models: list[dict[str, Any] | None] = []
    real_publish = session_stream.publish

    def _publish(conversation_id: str, event: dict[str, Any], *args: Any, **kwargs: Any) -> None:
        if event.get("type") == "session.usage" and conversation_id == session_id:
            published.append(event.get("total_cost_usd"))
            models.append(event.get("usage_by_model"))
        real_publish(conversation_id, event, *args, **kwargs)

    monkeypatch.setattr(session_stream, "publish", _publish)

    async def _report(cost: float) -> None:
        response = await hot_client.post(
            f"/v1/sessions/{session_id}/events", json=usage_report(cost)
        )
        assert response.status_code < 300, response.text

    await _report(1.0)
    await _report(1.0)
    child = store.create_conversation(
        parent_conversation_id=session_id, kind="sub_agent", title="helper:one"
    )
    store.set_session_usage(child.id, {"total_cost_usd": 2.0})
    await _report(1.0)
    await _report(4.0)
    await _report(3.0)
    assert published == [1.0, 1.0, 3.0, 6.0, 6.0]

    # The cost repeats, but the tokens are new.
    grown = usage_report(4.0)
    grown["data"] |= {"cumulative_input_tokens": 500, "model": "example-model"}
    response = await hot_client.post(f"/v1/sessions/{session_id}/events", json=grown)
    assert response.status_code < 300, response.text
    assert models[-1] is not None
    assert models[-1]["example-model"]["input_tokens"] == 500
    stored = store.get_session_usage_raw(session_id, use_cache=False)
    assert stored["total_cost_usd"] == 4.0


@pytest.mark.asyncio
async def test_a_low_report_never_undoes_spend_a_warm_cache_missed(
    hot_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The spend a report is clamped against comes from the row, not this process's cache."""
    server_store = get_conversation_store()
    monkeypatch.setattr(server_store._conv_cache, "_ttl_s", 60.0)
    session_id = await create_session(hot_client)
    store = SqlAlchemyConversationStore(db_uri)
    route = Route("POST", f"/v1/sessions/{session_id}/events", usage_report(1.0))
    assert (await hot_client.post(route.url, json=route.body)).status_code < 300
    assert (await hot_client.get(f"/v1/sessions/{session_id}")).status_code == 200
    # Another server process: the write reaches none of this one's caches.
    with store._session("another_replica") as session:
        row = session.get(SqlConversationMetadata, (0, session_id))
        row.session_usage = json.dumps({"total_cost_usd": 9.0})
    cached = server_store.try_get_conversation_cached(session_id)
    assert cached is not None and cached.session_usage["total_cost_usd"] == 1.0

    assert (await hot_client.post(route.url, json=usage_report(5.0))).status_code < 300
    stored = store.get_session_usage_raw(session_id, use_cache=False)
    assert stored["total_cost_usd"] == 9.0


def test_a_state_write_keeps_what_was_stored_beside_the_policy_state(db_uri: str) -> None:
    """A known document may be outdated: the plan saved since then must survive."""
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    plan = [{"content": "Ship it", "status": "in_progress", "activeForm": "Shipping it"}]

    def _document() -> str:
        with store._session("read_state") as session:
            return session.get(SqlConversationMetadata, (0, session_id)).session_state

    def _current() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        row = store.get_conversation(session_id, use_cache=False)
        assert row is not None
        return row.session_state, row.session_todos

    store.set_session_state(session_id, {"count": 1})
    before_plan = _document()
    store.set_session_todos(session_id, plan)
    saved_plan = _current()[1]
    assert saved_plan

    store.set_session_state(session_id, {"count": 2}, stored_document=before_plan)
    assert _current() == ({"count": 2}, saved_plan)
    store.set_session_state(session_id, {"count": 3}, stored_document=_document())
    assert _current() == ({"count": 3}, saved_plan)
    # The write lands in the caller's workspace and session only.
    other = store.create_conversation().id
    store.set_session_state(other, {"count": 9}, stored_document=_document())
    assert _current() == ({"count": 3}, saved_plan)


def test_concurrent_state_and_plan_writes_lose_neither(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    store.set_session_state(session_id, {"count": 0})
    start = threading.Barrier(2)

    def _count() -> None:
        start.wait()
        for number in range(1, 26):
            tree = _load_policy_tree(session_id, session_id, store)
            store.set_session_state(
                session_id, {"count": number}, stored_document=tree.state_document
            )

    def _plan() -> None:
        start.wait()
        for number in range(25):
            step = {"content": f"step {number}", "status": "pending", "activeForm": "Working"}
            store.set_session_todos(session_id, [step])

    with ThreadPoolExecutor(max_workers=2) as pool:
        for finished in [pool.submit(_count), pool.submit(_plan)]:
            finished.result()
    row = store.get_conversation(session_id, use_cache=False)
    assert row is not None
    assert row.session_state == {"count": 25}
    assert [todo["content"] for todo in row.session_todos] == ["step 24"]


def test_a_session_agent_reports_a_session_that_uses_it(db_uri: str) -> None:
    agents = SqlAlchemyAgentStore(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    template = agents.create("a" * 32, "template", "bundles/template")
    created = store.create_session_with_agent(
        agent_id="b" * 32,
        agent_name="own",
        agent_bundle_location="bundles/own",
        agent_description=None,
    )
    for agent_id, session_id in ((template.id, None), ("b" * 32, created.conversation.id)):
        agent = agents.get(agent_id, use_cache=False)
        assert agent is not None and agent.session_id == session_id
    assert agents.get("c" * 32, use_cache=False) is None
