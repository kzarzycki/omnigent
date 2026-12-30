"""
Regression tests for redundant conversation re-reads on the session
snapshot and usage paths.

``GET /v1/sessions/{id}`` authorizes the request and threads its own
conversation read into the snapshot builder — but the snapshot's
subtree-cost recompute calls ``load_session_usage`` WITHOUT the row's
``root_conversation_id``, so the tree root is re-derived by re-reading
the same conversation row the handler already holds. The same
"redundant read before a tree walk" shape recurs in the usage report
(per listed session) and in the turn-completion usage flush
(``external_session_usage`` → own-usage persist, subtree roll-up, and
ancestor publish each re-read the row). The flush keeps ONE extra read
by design: the own-usage persist's monotonic anti-forgery clamp must
baseline against a fresh row, not the request-start authorization row.

These tests pin the number of conversation POINT READS (statements
whose WHERE clause filters on ``conversations.id = ?``) each route
issues, counted at the SQL layer the way the policy-evaluate budget
test does — a store-call oracle cannot see a helper that issues three
statements per call. They FAIL while the redundancy exists and pass
once the already-fetched ``root_conversation_id`` is threaded through
to every tree-scan call.

Two shapes a point-read count alone cannot see, covered below:

* A read issued by a **collaborator** the snapshot calls rather than by
  the snapshot itself. The runner router point-reads the conversation
  when the caller doesn't hand over the row it already holds; a test
  app with no router wired never reaches that read, so the count stays
  at 1 whether or not the row is passed. Asserted on the argument
  instead of the SQL.
* A duplicated **tree scan**. The usage report reads no extra rows per
  listed session, yet loaded each session's tree twice — once for the
  sums and once for the harness roll-up. Tree scans filter on
  ``root_conversation_id``, so they need their own counter.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.utils import _engine_cache
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio


@contextmanager
def _capture_sql(db_uri: str) -> Iterator[list[str]]:
    """
    Capture every non-PRAGMA SQL statement executed on the test engine.

    :param db_uri: The test database URI (keys the shared engine cache).
    :returns: Context manager yielding the list statements append to.
    """
    from sqlalchemy import event as sa_event

    engine = _engine_cache[db_uri]
    statements: list[str] = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        if not statement.lstrip().upper().startswith("PRAGMA"):
            statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        yield statements
    finally:
        sa_event.remove(engine, "before_cursor_execute", _on_exec)


def _conversation_point_reads(statements: list[str]) -> list[str]:
    """
    Filter to point reads of a single conversation row.

    A ``get_conversation`` call issues a row read of the shape
    ``SELECT ... FROM conversations WHERE ... conversations.id = ?``
    (plus separate metadata/labels reads, not matched here). Tree scans
    filter on ``root_conversation_id`` in their WHERE clause and do not
    match. Only the WHERE clause is inspected — the row SELECT's column
    list also names ``root_conversation_id``, which must not exclude it.

    :param statements: Raw captured SQL statements.
    :returns: The matching statements (normalized whitespace).
    """
    matches: list[str] = []
    for raw in statements:
        normalized = " ".join(raw.split())
        if "FROM conversations" not in normalized or " WHERE " not in normalized:
            continue
        where = normalized.split(" WHERE ", 1)[1]
        if "conversations.id = " in where and "root_conversation_id" not in where:
            matches.append(normalized)
    return matches


def _conversation_tree_scans(statements: list[str]) -> list[str]:
    """
    Filter to tree scans — reads of every row under one tree root.

    Complement of :func:`_conversation_point_reads`: a tree page load
    filters on ``conversations.root_conversation_id = ?``. Counting these
    separately catches a caller that loads the same tree twice, which costs
    no extra point read and is therefore invisible to that counter.

    :param statements: Raw captured SQL statements.
    :returns: The matching statements (normalized whitespace).
    """
    matches: list[str] = []
    for raw in statements:
        normalized = " ".join(raw.split())
        if "FROM conversations" not in normalized or " WHERE " not in normalized:
            continue
        where = normalized.split(" WHERE ", 1)[1]
        if "root_conversation_id = " in where:
            matches.append(normalized)
    return matches


async def _create_session(client: httpx.AsyncClient, agent_id: str) -> dict[str, Any]:
    """
    Create a session bound to *agent_id* via the public API.

    :param client: Test HTTP client.
    :param agent_id: Agent to bind, e.g. ``"ag_abc123"``.
    :returns: The ``POST /v1/sessions`` response body.
    """
    resp = await client.post("/v1/sessions", json={"agent_id": agent_id})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def test_create_reuses_inserted_conversation(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A create without initial items must not point-read its new row."""
    agent = await create_test_agent(client)

    with _capture_sql(db_uri) as statements:
        resp = await client.post(
            "/v1/sessions",
            json={"agent_id": agent["id"], "labels": {"source": "create"}},
        )

    assert resp.status_code == 201, resp.text
    assert resp.json()["labels"]["source"] == "create"
    point_reads = _conversation_point_reads(statements)
    assert point_reads == [], (
        "create point-read the row it had just inserted instead of reusing the "
        f"authoritative create result: statements={point_reads}"
    )


async def test_create_rereads_after_initial_items(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Initial-item persistence keeps one refresh for the current snapshot."""
    agent = await create_test_agent(client)
    payload = {
        "agent_id": agent["id"],
        "initial_items": [
            {
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "hello"}],
                },
            }
        ],
    }

    with _capture_sql(db_uri) as statements:
        resp = await client.post("/v1/sessions", json=payload)

    assert resp.status_code == 201, resp.text
    point_reads = _conversation_point_reads(statements)
    assert len(point_reads) == 2, (
        "create with initial items should read once while appending and refresh "
        "exactly once after persistence; "
        f"statements={point_reads}"
    )


async def test_snapshot_reads_conversation_once(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    ``GET /v1/sessions/{id}`` point-reads the conversation row at most once on
    a cold read (the authorization read the handler threads into the builder)
    and serves subsequent warm reads from the hot-read cache with zero
    conversation point reads.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # First read (cold hot-read cache): at most 1 conversation point read.
    with _capture_sql(db_uri) as cold_statements:
        cold_resp = await client.get(
            f"/v1/sessions/{sid}?include_items=false&include_liveness=false"
        )

    assert cold_resp.status_code == 200, cold_resp.text
    cold_point_reads = _conversation_point_reads(cold_statements)
    assert len(cold_point_reads) == 1, (
        f"cold snapshot issued {len(cold_point_reads)} conversation point reads "
        f"(expected 1: the authorization read); the subtree-cost recompute "
        f"is re-deriving the tree root instead of reusing the authorized "
        f"row's root_conversation_id. statements={cold_point_reads}"
    )

    # Second read (warm hot-read cache): zero conversation point reads.
    with _capture_sql(db_uri) as warm_statements:
        resp = await client.get(f"/v1/sessions/{sid}?include_items=false&include_liveness=false")

    assert resp.status_code == 200, resp.text
    warm_point_reads = _conversation_point_reads(warm_statements)
    assert len(warm_point_reads) == 0, (
        f"warm snapshot issued {len(warm_point_reads)} conversation point reads "
        f"(expected 0 from hot-read cache). statements={warm_point_reads}"
    )


async def test_snapshot_does_not_trace_a_missing_runner_to_its_host(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An optional runner probe needs no retry address. Resource requests still do."""
    from uuid import uuid4

    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.host_registry import HostRegistry
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.host_store import HostStore

    agent = await create_test_agent(client)
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host = hosts.upsert_on_connect(uuid4().hex, "other-host", "owner@example.test")
    parent = store.create_conversation(
        agent_id=agent["id"], host_id=host.host_id, workspace="/work"
    )
    child = store.create_conversation(
        agent_id=agent["id"],
        kind="sub_agent",
        parent_conversation_id=parent.id,
        runner_id=uuid4().hex,
    )
    router = RunnerRouter(
        registry=TunnelRegistry(),
        conversation_store=store,
        host_registry=HostRegistry(),
        host_store=hosts,
    )
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: router)
    # Only a deployment sharded by host answers with the replica to retry on.
    monkeypatch.setattr("omnigent.server.routes._host_launch._host_sharded", True)
    path = f"/v1/sessions/{child.id}"
    with _capture_sql(db_uri) as statements:
        snapshot = await client.get(
            f"{path}?include_items=false&include_liveness=false&include_usage=false"
        )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["id"] == child.id
    resources = await client.get(f"{path}/resources")
    assert resources.status_code == 400, resources.text
    assert resources.json()["error"]["code"] == "wrong_replica"
    assert resources.json()["error"]["slice_key"] == host.host_id
    assert len(_conversation_point_reads(statements)) == 1, statements
    assert not any("FROM hosts" in sql for sql in statements), statements


async def test_usage_report_does_not_reread_listed_conversations(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    ``GET /v1/usage`` must not point-read each listed session's row again.

    The report pages sessions with ``list_conversations`` (rows already in
    hand) and then calls ``load_session_usage(conv.id, store)`` per session
    WITHOUT ``conv.root_conversation_id`` — so every listed session costs an
    extra point read of a row the loop is already holding.
    """
    agent = await create_test_agent(client)
    first = await _create_session(client, agent["id"])
    second = await _create_session(client, agent["id"])
    assert first["id"] != second["id"]

    # Warm any caches so the counted request is steady-state.
    warm = await client.get("/v1/usage")
    assert warm.status_code == 200, warm.text

    with _capture_sql(db_uri) as statements:
        resp = await client.get("/v1/usage")

    assert resp.status_code == 200, resp.text
    point_reads = _conversation_point_reads(statements)
    assert len(point_reads) == 0, (
        f"usage report issued {len(point_reads)} conversation point reads "
        f"for rows its own list page already fetched; load_session_usage "
        f"should receive each row's root_conversation_id. "
        f"statements={point_reads}"
    )


async def test_usage_flush_reads_conversation_twice(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A turn-completion usage flush point-reads the conversation exactly twice.

    ``POST /v1/sessions/{id}/events`` with ``external_session_usage`` (the
    native harnesses' turn-completion usage report) previously read the
    same conversation row four times: the route's access check, the
    own-usage persist (``_persist_native_cumulative_usage``), the subtree
    roll-up (``load_session_usage`` without a root), and the ancestor
    publish (``_publish_subtree_cost_to_ancestors`` without the row).

    Two reads are each independently required and stay:

    - the route's access check (authorization);
    - the own-usage persist's read — its baseline for the monotonic
      forged-low-report clamp and the daily-rollup delta MUST be fresh,
      not the request-start row, or a replayed low report racing a real
      one gets a wider window to lower the persisted/enforced cost and
      double-count the daily rollup.

    The read-only tree walks (subtree roll-up, ancestor publish) reuse the
    access-check row's immutable ``root_conversation_id`` (verified against
    the tree it produces), so they cost no extra row read.
    """
    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    payload = {
        "type": "external_session_usage",
        "data": {"context_tokens": 100, "cumulative_cost_usd": 0.10},
    }
    # Warm caches (e.g. model resolution via the agent cache) on another session
    # of the same agent, so the measured flush's tree is idle and rolls up now.
    other = await _create_session(client, agent["id"])
    warm = await client.post(f"/v1/sessions/{other['id']}/events", json=payload)
    assert warm.status_code == 202, warm.text

    with _capture_sql(db_uri) as statements:
        resp = await client.post(f"/v1/sessions/{sid}/events", json=payload)

    assert resp.status_code == 202, resp.text
    # The roll-up ran within the capture: its spawn-tree listing is here.
    assert any(
        "root_conversation_id = " in " ".join(s.split()).split(" WHERE ", 1)[-1]
        for s in statements
        if " WHERE " in " ".join(s.split())
    ), statements
    point_reads = _conversation_point_reads(statements)
    assert len(point_reads) == 1, (
        f"usage flush issued {len(point_reads)} full conversation point reads "
        f"(expected 1: the session's first access check; subtree roll-up and "
        f"ancestor publish reuse root_conversation_id). statements={point_reads}"
    )
    usage_baseline_reads = [
        " ".join(raw.split())
        for raw in statements
        if " ".join(raw.split()).startswith("SELECT omnigent_conversation_metadata.session_usage ")
    ]
    assert len(usage_baseline_reads) == 1, (
        f"usage flush issued {len(usage_baseline_reads)} fresh usage baseline reads "
        f"(expected 1: monotonic clamp must bypass hot-read cache and read "
        f"session_usage directly from SQL). all_statements={statements}"
    )


async def test_snapshot_hands_its_row_to_the_runner_router(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The snapshot must pass its authorized row to the runner router.

    ``client_for_session_resources`` point-reads the conversation when the
    caller doesn't supply one — a second read of the row the snapshot is
    already holding, and on a split-DB deployment one round trip per
    backend. The point-read counter above cannot see it: the router is a
    collaborator, and a test app with none wired never reaches its read.
    So assert on what the snapshot hands over.

    Every session open, every reconnect and every ``PATCH`` response builds
    a snapshot, so this is the most frequently paid duplicate of the set.
    """
    from omnigent import runtime as omnigent_runtime
    from omnigent.errors import ErrorCode, OmnigentError

    received: list[object] = []

    class _RecordingRouter:
        """Router stand-in recording the ``conversation`` it was handed."""

        def client_for_session_resources(
            self,
            conversation_id: str,
            *,
            conversation: object | None = None,
        ) -> object:
            """Record the row, then decline like an unbound session does."""
            del conversation_id
            received.append(conversation)
            # The snapshot treats "no runner bound" as a normal outcome, so
            # declining here exercises the same path a real unbound session
            # takes without needing a live runner.
            raise OmnigentError("no runner bound", code=ErrorCode.CONFLICT)

    agent = await create_test_agent(client)
    session = await _create_session(client, agent["id"])
    sid = session["id"]

    # The snapshot resolves the router through ``omnigent.runtime`` at call
    # time, so patch it there rather than on the importing module.
    monkeypatch.setattr(omnigent_runtime, "get_runner_router", lambda: _RecordingRouter())
    resp = await client.get(f"/v1/sessions/{sid}?include_items=false&include_liveness=false")

    assert resp.status_code == 200, resp.text
    assert len(received) == 1, f"expected one router lookup, got {len(received)}"
    handed = received[0]
    assert handed is not None, (
        "the snapshot called the runner router without its conversation, so the "
        "router re-reads the row the snapshot already holds; pass conversation=conv"
    )
    assert getattr(handed, "id", None) == sid


async def test_usage_report_loads_each_session_tree_once(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    ``GET /v1/usage`` must not scan a spawn tree per listed session.

    With the usage page enabled the report needs both the subtree sums and
    the tree's rows (to roll up which harnesses ran in it). Asking for the
    sums and then re-loading the tree paged every listed session's tree
    twice — no extra point read, so the counter above stays satisfied while
    the scan count doubles with the page size.

    The page-details branch is gated on a release feature resolved when the
    router is built, so this mounts its own usage router with the feature on
    rather than trying to flip it after the shared app exists.
    """
    from fastapi import FastAPI

    from omnigent.server.feature_flags import Feature, FeatureFlags
    from omnigent.server.routes.usage import create_usage_router
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    agent = await create_test_agent(client)
    sessions = [await _create_session(client, agent["id"]) for _ in range(3)]
    assert len({s["id"] for s in sessions}) == 3

    detailed = FastAPI()
    detailed.include_router(
        create_usage_router(
            SqlAlchemyConversationStore(db_uri),
            feature_flags=FeatureFlags(frozenset({Feature.USAGE_PAGE})),
        ),
        prefix="/v1",
    )
    transport = httpx.ASGITransport(app=detailed)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as detailed_client:
        # Warm any caches so the counted request is steady-state.
        warm = await detailed_client.get("/v1/usage")
        assert warm.status_code == 200, warm.text

        with _capture_sql(db_uri) as statements:
            resp = await detailed_client.get("/v1/usage")

    assert resp.status_code == 200, resp.text
    # Count against what the report listed, not what this test created: the
    # report is user-scoped and the workspace may hold other rows.
    listed = len(resp.json()["sessions"])
    assert listed >= len(sessions)
    scans = _conversation_tree_scans(statements)
    # Trees load in one batched read per listing page, so scans must not grow
    # with the number of listed sessions.
    assert len(scans) <= 1, (
        f"usage report issued {len(scans)} per-root tree scans for {listed} listed "
        f"sessions; trees should load in one batched read per page. statements={scans}"
    )


@contextmanager
def _count_checkouts(db_uri: str) -> Iterator[list[int]]:
    """
    Count pool checkouts on the test engine.

    Each checkout is a pre-ping, a transaction and a reset on a networked
    database, so it is the cost a polled route pays per store call.

    :param db_uri: The test database URI (keys the shared engine cache).
    :returns: Context manager yielding a one-element list holding the count.
    """
    from sqlalchemy import event as sa_event

    engine = _engine_cache[db_uri]
    count = [0]

    def _on_checkout(*_args: object) -> None:
        count[0] += 1

    sa_event.listen(engine, "checkout", _on_checkout)
    try:
        yield count
    finally:
        sa_event.remove(engine, "checkout", _on_checkout)


async def test_polled_session_reads_stay_within_checkout_budget(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """
    A supervisor's 5 s poll (session read + items page) must not open a pool
    checkout per store call.

    The snapshot's items, liveness and subtree usage ride the authorization
    checkout, and the items route authorizes, checks existence and reads its
    page over one checkout, so each route stays at a small constant.
    """
    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]
    for _ in range(2):  # warm the agent cache so the counted requests are steady-state
        await client.get(f"/v1/sessions/{sid}")
        await client.get(f"/v1/sessions/{sid}/items?limit=100")

    with _count_checkouts(db_uri) as session_read:
        resp = await client.get(f"/v1/sessions/{sid}")
    assert resp.status_code == 200, resp.text
    with _count_checkouts(db_uri) as items_read:
        resp = await client.get(f"/v1/sessions/{sid}/items?limit=100")
    assert resp.status_code == 200, resp.text

    # One checkout: authorization + conversation + agent row + items + liveness + usage.
    assert session_read[0] <= 1, f"session read took {session_read[0]} pool checkouts (max 1)"
    assert items_read[0] <= 1, f"items read took {items_read[0]} pool checkouts (max 1)"


async def test_health_batch_liveness_reads_share_one_checkout(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    ``GET /health?session_ids=`` on a host-bound session runs its connectivity
    and host reads over one pool checkout, not one per read.
    """
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    host_id = "2fd786c75c03cfbbec099a6820c08b62"
    conversation_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    host_store.upsert_on_connect(host_id, "laptop", "alice@example.com")
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        host_store=host_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )
    session = conversation_store.create_conversation(
        runner_id="rnr_example", host_id=host_id, workspace="/tmp/ws"
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as health_client:
        await health_client.get(f"/health?session_ids={session.id}")  # warm
        with _count_checkouts(db_uri) as health_read:
            resp = await health_client.get(f"/health?session_ids={session.id}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["sessions"][session.id]["host_online"] is True

    assert health_read[0] <= 1, f"health read took {health_read[0]} pool checkouts (max 1)"


async def test_subscriptions_list_stays_within_sql_and_checkout_budget(
    db_uri: str,
    tmp_path: Path,
) -> None:
    """
    ``GET /v1/sessions/{id}/subscriptions`` must stay O(1) in SQL queries and
    pool checkouts as target count scales (batched parent + permission reads).
    """
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    conversations = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    owner = "owner@example.com"
    other = "other@example.com"
    admin = "admin@example.com"
    permissions.ensure_user(owner)
    permissions.ensure_user(other)
    permissions.ensure_user(admin, is_admin=True)
    agent = agents.create(
        agent_id="9f12a7b4c3d841a08e6e21c012345678", name="sub-agent", bundle_location="unused"
    )
    watcher = conversations.create_conversation(agent_id=agent.id, title="watcher")
    permissions.grant(owner, watcher.id, LEVEL_OWNER)

    expected_targets: dict[str, int | None] = {}
    for index in range(25):
        target = conversations.create_conversation(agent_id=agent.id, title=f"t-{index}")
        permissions.grant(owner, target.id, LEVEL_OWNER)
        quiet = 60 if index % 3 == 0 else None
        conversations.add_session_subscription(watcher.id, target.id, quiet_seconds=quiet)
        expected_targets[target.id] = quiet
    # Sub-agent children inherit permission from watcher (exercises batched parent walk).
    for index in range(15):
        child = conversations.create_conversation(
            agent_id=agent.id,
            kind="sub_agent",
            parent_conversation_id=watcher.id,
            title=f"child-{index}",
        )
        conversations.add_session_subscription(watcher.id, child.id)
        expected_targets[child.id] = None
    # Unaccessible target owned by another user must be filtered out.
    foreign = conversations.create_conversation(agent_id=agent.id, title="foreign")
    permissions.grant(other, foreign.id, LEVEL_OWNER)
    conversations.add_session_subscription(watcher.id, foreign.id)

    app = create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversations,
        artifact_store=artifact_store,
        permission_store=permissions,
        auth_provider=UnifiedAuthProvider(
            source="header",
            local_single_user=False,
            header_name="X-Forwarded-Email",
            header_strip_prefix="",
        ),
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )
    headers = {"X-Forwarded-Email": owner}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as auth_client:
        await auth_client.get(
            f"/v1/sessions/{watcher.id}/subscriptions?limit=100", headers=headers
        )
        with _capture_sql(db_uri) as statements, _count_checkouts(db_uri) as checkouts:
            resp = await auth_client.get(
                f"/v1/sessions/{watcher.id}/subscriptions?limit=100", headers=headers
            )
        # Admin caller bypasses grant lookup; route must still return 404 for a missing subscriber.
        missing_resp = await auth_client.get(
            "/v1/sessions/ffffffffffffffffffffffffffffffff/subscriptions",
            headers={"X-Forwarded-Email": admin},
        )

    assert resp.status_code == 200, resp.text
    assert missing_resp.status_code == 404, missing_resp.text
    body = resp.json()
    returned = {item["session_id"]: item.get("quiet_seconds") for item in body["data"]}
    assert returned == expected_targets
    assert foreign.id not in returned
    assert len(statements) <= 12, f"40-target subscriptions list ran {len(statements)} SQL queries"
    assert checkouts[0] <= 1, f"subscriptions list took {checkouts[0]} pool checkouts"


async def test_patch_session_and_fast_json_routes_preserve_headers_and_schema(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Fast JSON serialization and PATCH consolidation preserve exact response
    headers (``Cache-Control: no-store``), schema fields, explicit null tokens,
    and bounded SQL queries (including skipping redundant writes on label-only PATCH).
    """
    from omnigent.server.schemas import SessionResponse
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    agent = await create_test_agent(client)
    sid = (await _create_session(client, agent["id"]))["id"]

    # Warm caches before measuring.
    await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "external_assistant_message",
            "data": {"agent": "alias-check-model", "text": "hello alias"},
        },
    )
    await client.get(f"/v1/sessions/{sid}")
    await client.patch(f"/v1/sessions/{sid}", json={"title": "warmed"})

    # GET /v1/sessions/{id} preserves Cache-Control: no-store, by_alias=True, and schema.
    get_resp = await client.get(f"/v1/sessions/{sid}")
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.headers.get("cache-control") == "no-store"
    assert get_resp.headers.get("content-type", "").startswith("application/json")
    get_body = get_resp.json()
    SessionResponse.model_validate({**get_body, "items": []})
    assistant_items = [
        item
        for item in get_body["items"]
        if item["type"] == "message" and item["data"]["role"] == "assistant"
    ]
    assert len(assistant_items) == 1
    assert assistant_items[0]["data"]["model"] == "alias-check-model"

    # GET /v1/sessions preserves explicit null token fields and page_boundary.
    list_resp = await client.get("/v1/sessions?limit=20")
    assert list_resp.status_code == 200, list_resp.text
    list_body = list_resp.json()
    assert list_body["object"] == "list"
    assert "page_boundary" in list_body
    row = next(item for item in list_body["data"] if item["id"] == sid)
    assert "input_tokens" in row and "output_tokens" in row

    # GET /v1/sessions/{id}/items returns valid PaginatedList shape.
    items_resp = await client.get(f"/v1/sessions/{sid}/items?limit=10")
    assert items_resp.status_code == 200, items_resp.text
    assert items_resp.json()["object"] == "list"

    # Spy on update_conversation_with_changes so label-only skip is directly verified.
    update_calls = 0
    original_update = SqlAlchemyConversationStore.update_conversation_with_changes

    def _counting_update(self: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal update_calls
        update_calls += 1
        return original_update(self, *args, **kwargs)

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "update_conversation_with_changes", _counting_update
    )

    # Label-only PATCH skips update_conversation_with_changes and stays within SQL budget.
    with _capture_sql(db_uri) as label_sql:
        patch_resp = await client.patch(
            f"/v1/sessions/{sid}",
            json={"labels": {"status.line": "working"}},
        )
    assert patch_resp.status_code == 200, patch_resp.text
    parsed = SessionResponse.model_validate(patch_resp.json())
    assert parsed.labels.get("status.line") == "working"
    assert update_calls == 0, "label-only PATCH must skip update_conversation_with_changes"
    assert len(label_sql) <= 25, f"label-only PATCH ran {len(label_sql)} SQL statements"

    # Title PATCH still invokes update_conversation_with_changes exactly once.
    title_resp = await client.patch(f"/v1/sessions/{sid}", json={"title": "renamed"})
    assert title_resp.status_code == 200, title_resp.text
    assert SessionResponse.model_validate(title_resp.json()).title == "renamed"
    assert update_calls == 1


async def test_latest_assistant_text_from_store_scans_incrementally(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``_latest_assistant_text_from_store`` reads a small initial batch first and
    only expands when newer items are non-assistant, while preserving
    ``stop_at_user_message`` and ``response_id`` semantics.
    """
    from omnigent.entities import (
        MessageData,
        NewConversationItem,
    )
    from omnigent.server.routes._sessions.helpers import _latest_assistant_text_from_store
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation()

    # Case 1: assistant message is the newest item — single small batch (limit=10).
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
                response_id="resp_user_0",
            ),
            NewConversationItem(
                type="message",
                data=MessageData(
                    role="assistant",
                    agent="assistant",
                    content=[{"type": "output_text", "text": "first reply"}],
                ),
                response_id="resp_1",
            ),
        ],
    )
    limits_seen: list[int] = []
    original_list_items = store.list_items

    def _recording_list_items(*args: Any, **kwargs: Any):
        limit = kwargs.get("limit", args[1] if len(args) > 1 else 100)
        limits_seen.append(limit)
        return original_list_items(*args, **kwargs)

    store.list_items = _recording_list_items  # type: ignore[method-assign]
    assert _latest_assistant_text_from_store(store, conv.id) == "first reply"
    assert limits_seen == [10]

    # Case 2: 14 empty-content assistant messages appended after the text reply —
    # expands from the first small batch (limit=10) to the second batch (limit=100).
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                data=MessageData(
                    role="assistant",
                    agent="assistant",
                    content=[],
                ),
                response_id=f"resp_blank_{i}",
            )
            for i in range(14)
        ],
    )
    limits_seen.clear()
    assert _latest_assistant_text_from_store(store, conv.id) == "first reply"
    assert limits_seen == [10, 100]

    # Case 3: response_id filter ignores non-matching assistant messages.
    assert _latest_assistant_text_from_store(store, conv.id, response_id="resp_other") is None
    assert _latest_assistant_text_from_store(store, conv.id, response_id="resp_1") == "first reply"

    # Case 4: stop_at_user_message stops before older assistant replies.
    store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "next"}]),
                response_id="resp_user_2",
            )
        ],
    )
    assert _latest_assistant_text_from_store(store, conv.id, stop_at_user_message=True) is None
    assert (
        _latest_assistant_text_from_store(store, conv.id, stop_at_user_message=False)
        == "first reply"
    )

    # Case 5: scan stops at _EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT without reading past the cap.
    from omnigent.server.routes._sessions import helpers as session_helpers

    monkeypatch.setattr(session_helpers, "_EXTERNAL_STATUS_ASSISTANT_SCAN_LIMIT", 12)
    assert _latest_assistant_text_from_store(store, conv.id, stop_at_user_message=False) is None


async def test_filter_accessible_sessions_handles_mixed_uuid_spellings(
    db_uri: str,
) -> None:
    """
    ``filter_accessible_sessions`` matches ``check_session_access`` on real SQLite
    stores when candidates use dashed, compact, or mixed UUID spellings.
    """
    import uuid

    from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
    from omnigent.server.permissions import check_session_access, filter_accessible_sessions
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    owner = "owner@example.com"
    stranger = "stranger@example.com"
    permissions.ensure_user(owner)
    permissions.ensure_user(stranger)

    root = conversations.create_conversation(title="root")
    child = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id, title="child"
    )
    grandchild = conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=child.id, title="grandchild"
    )
    other = conversations.create_conversation(title="other")
    permissions.grant(owner, root.id, LEVEL_OWNER)
    permissions.grant(stranger, other.id, LEVEL_OWNER)

    dashed_root = str(uuid.UUID(root.id))
    dashed_child = str(uuid.UUID(child.id))
    dashed_grandchild = str(uuid.UUID(grandchild.id))
    dashed_other = str(uuid.UUID(other.id))

    for candidates in (
        [dashed_root, dashed_child, dashed_grandchild, dashed_other],
        [dashed_root, root.id, dashed_child, grandchild.id, other.id],
    ):
        for user in (owner, stranger):
            for level in (LEVEL_READ, LEVEL_EDIT):
                expected = {
                    cid
                    for cid in candidates
                    if check_session_access(user, cid, level, permissions, conversations)
                }
                actual = filter_accessible_sessions(
                    user, candidates, level, permissions, conversations
                )
                assert actual == expected, (
                    f"mismatch for user={user} level={level} candidates={candidates}"
                )


async def test_project_families_passes_include_detail_blobs_false(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``project_families`` requests summary family rows with ``include_detail_blobs=False``."""
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.session_families import project_families
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    owner = "owner@example.com"
    permissions.ensure_user(owner)

    source = conversations.create_conversation(title="source")
    sibling = conversations.create_conversation(title="sibling")
    permissions.grant(owner, source.id, LEVEL_OWNER)
    permissions.grant(owner, sibling.id, LEVEL_OWNER)
    conversations.add_new_sibling(source.id, sibling.id, user_id=owner)
    refreshed = conversations.get_conversation(source.id)
    assert refreshed is not None and refreshed.family_id is not None

    seen_calls: list[tuple[list[str], bool]] = []
    original = conversations.get_conversations

    def _spy(ids: list[str], *, include_detail_blobs: bool = True) -> dict[str, Any]:
        seen_calls.append((list(ids), include_detail_blobs))
        return original(ids, include_detail_blobs=include_detail_blobs)

    monkeypatch.setattr(conversations, "get_conversations", _spy)
    rows, families = project_families(conversations, permissions, [refreshed], owner, expand=True)
    # Only the missing sibling is hydrated, with detail blobs deferred.
    assert seen_calls == [([sibling.id], False)]
    assert {row.id for row in rows} == {source.id, sibling.id}
    assert source.id in families and sibling.id in families
