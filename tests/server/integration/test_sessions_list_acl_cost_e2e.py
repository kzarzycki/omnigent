"""Regression guard: ``GET /v1/sessions`` must not pay an
O(all-accessible-conversations) cost per request.

The bug: the ACL filter in ``list_conversations`` pre-fetches **every**
conversation id the caller can access into Python and re-binds them all as an
``IN (...)`` clause on the conversations query, so a ``limit=1`` page request
marshals N ids out of the database and N back in (an ~88 KB statement for a
2303-session user in the report) before a single requested row is considered.

These tests drive the real user journey — an authenticated user requesting one
page of their session list over HTTP — against the full app (header auth +
permission store, both stores on one database, the same-bind mode where the
ACL pushdown is valid), and assert on the SQL the request actually executes:

- no statement may bind O(all-accessible) parameters, and
- the per-request SQL cost must not grow with the caller's total
  accessible-session count.

Both fail on the prefetch + ``IN (...)`` implementation and pass once the ACL
is pushed into the conversations query (e.g. a correlated ``EXISTS``), however
the fix is shaped. Split-database deployments (separate Omnigent / AP engines)
keep the prefetch as a fallback — that mode is covered by
``tests/stores/test_conversation_store_split_db.py``, not here.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import event

from omnigent.db.utils import get_or_create_engine
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.routes._sessions.helpers import (
    _pending_elicitation_snapshot_for_session,
    _pending_elicitation_snapshots,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)
from tests.server.conftest import ControllableMockClient

pytestmark = pytest.mark.asyncio

# Accessible-session counts for the two seeded users. Large enough that an
# O(all-accessible) bind blast is unmistakable against the thresholds below,
# small enough to seed in well under a second.
_N_MANY = 250
_N_FEW = 20

# A fixed statement never legitimately needs this many bind parameters to
# return one page: the page query binds the workspace + a handful of filter
# values, and follow-up batch queries (labels, metadata) bind at most the
# page's own ids. The buggy path binds all N accessible ids (~252 for the
# many-user) and trips this immediately.
_MAX_SANE_BINDS = 50

_USER_MANY = "acl-cost-many@example.com"
_USER_FEW = "acl-cost-few@example.com"


# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture()
def acl_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    """App with header auth + permission store — the multi-user posture
    where ``GET /v1/sessions`` applies the per-user ACL filter.

    Both stores share ``db_uri`` (one engine), i.e. the same-bind mode in
    which the ACL pushdown is valid and the Python-side prefetch is pure
    overhead.

    :param runtime_init: Fixture that initializes the runtime with a mock LLM.
    :param db_uri: Test database URI.
    :param tmp_path: Pytest temporary directory fixture.
    :param monkeypatch: Pytest env patcher, reverted per test.
    """
    # Clear every auth-related ambient variable the provider reads at request
    # time, so an environment that exports one (e.g. a custom identity header
    # name or single-user mode) can't change which header authenticates the
    # seeded users below.
    for var in (
        "OMNIGENT_AUTH_ENABLED",
        "OMNIGENT_AUTH_PROVIDER",
        "OMNIGENT_AUTH_HEADER",
        "OMNIGENT_AUTH_HEADER_STRIP_PREFIX",
        "OMNIGENT_LOCAL_SINGLE_USER",
    ):
        monkeypatch.delenv(var, raising=False)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        # Strict header mode (the deployed multi-user posture), constructed
        # directly so ambient OMNIGENT_* env vars can't flip the mode.
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )


@pytest_asyncio.fixture()
async def acl_client(
    acl_app: FastAPI,
    mock_llm: ControllableMockClient,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the auth-enabled app.

    No harness process manager: these tests only list sessions, they never
    run a turn.
    """
    transport = httpx.ASGITransport(app=acl_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    mock_llm.release_all()


@pytest.fixture()
def seeded_users(db_uri: str) -> dict[str, int]:
    """Seed two users' sessions through the app's own create path.

    ``create_conversation`` + an owner grant is exactly what
    ``POST /v1/sessions`` persists per created session; driving the store
    APIs directly just skips the (irrelevant, slow) bundle upload.

    :param db_uri: Test database URI.
    :returns: ``{user_id: accessible_count}`` for the seeded users.
    """
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    agent_id = uuid.uuid4().hex  # hex uuid, as the agent store issues
    counts = {_USER_MANY: _N_MANY, _USER_FEW: _N_FEW}
    for user, n in counts.items():
        for i in range(n):
            conv = conv_store.create_conversation(
                title=f"{user.split('@')[0]}-{i}",
                agent_id=agent_id,
            )
            perm_store.grant(user, conv.id, LEVEL_OWNER)
    return counts


class _SqlCapture:
    """Record every statement (and its bind count) an engine executes."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, int]] = []

    def __call__(
        self,
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        n_binds = len(parameters) if isinstance(parameters, (tuple, list, dict)) else 0
        self.statements.append((statement, n_binds))

    def relevant(self) -> list[tuple[str, int]]:
        """Statements touching the tables on the session-list path.

        Filters out PRAGMAs and unrelated background queries so the
        assertions can't flake on incidental engine traffic.
        """
        keep = ("conversations", "session_permissions", "conversation_labels")
        return [(stmt, n) for stmt, n in self.statements if any(table in stmt for table in keep)]

    def max_binds(self) -> int:
        return max((n for _, n in self.relevant()), default=0)


@pytest.fixture()
def sql_capture(db_uri: str) -> Iterator[_SqlCapture]:
    """Attach a bind-count capture to the app's (cached) engine."""
    engine = get_or_create_engine(db_uri)
    capture = _SqlCapture()
    event.listen(engine, "before_cursor_execute", capture)
    yield capture
    event.remove(engine, "before_cursor_execute", capture)


async def _list_one(
    client: httpx.AsyncClient,
    user: str,
    capture: _SqlCapture,
) -> None:
    """Request one page of the user's session list, capturing its SQL."""
    capture.statements.clear()
    resp = await client.get(
        "/v1/sessions",
        params={"limit": 1},
        headers={"X-Forwarded-Email": user},
    )
    assert resp.status_code == 200, resp.text
    assert len(resp.json()["data"]) == 1


# ── Tests ─────────────────────────────────────────────────────────────


async def test_sessions_list_page_binds_are_bounded(
    acl_client: httpx.AsyncClient,
    seeded_users: dict[str, int],
    sql_capture: _SqlCapture,
) -> None:
    """A ``limit=1`` list request must not bind O(all-accessible) params.

    Journey: a user who has accumulated many sessions opens the app, which
    fetches a page of their session list. The request's SQL must be bounded
    by the page, not by the user's total accessible-session count — the bug
    re-binds all N accessible ids into an ``IN (...)`` clause (N+2 binds,
    an ~88 KB statement at the report's 2303 sessions) to return one row.
    """
    await _list_one(acl_client, _USER_MANY, sql_capture)

    offenders = [(stmt, n) for stmt, n in sql_capture.relevant() if n > _MAX_SANE_BINDS]
    assert not offenders, (
        f"GET /v1/sessions?limit=1 for a user with {_N_MANY} accessible "
        f"sessions executed statement(s) binding O(all-accessible) "
        f"parameters — the ACL prefetch is being re-bound as IN (...) "
        f"instead of pushed into the query: "
        + "; ".join(f"binds={n}: {' '.join(s.split())[:120]}" for s, n in offenders)
    )


async def test_sessions_list_cost_does_not_scale_with_accessible_total(
    acl_client: httpx.AsyncClient,
    seeded_users: dict[str, int],
    sql_capture: _SqlCapture,
) -> None:
    """Per-request SQL cost must be flat across accessible-session counts.

    The same ``limit=1`` request is made by a user with ``_N_FEW`` accessible
    sessions and one with ``_N_MANY``. Under the bug the many-user's page
    query binds ~N_MANY parameters while the few-user's binds ~N_FEW — the
    O(all-accessible) signature. After the pushdown both requests bind the
    same small, fixed number of values, so the many-user's maximum bind
    count may not exceed the few-user's by more than a fixed slack.
    """
    await _list_one(acl_client, _USER_FEW, sql_capture)
    few_binds = sql_capture.max_binds()

    await _list_one(acl_client, _USER_MANY, sql_capture)
    many_binds = sql_capture.max_binds()

    # Fixed slack, NOT proportional to N: a compliant implementation's bind
    # count is invariant in the accessible total (few extra filter values at
    # most). The buggy path shows ~(_N_MANY - _N_FEW) ≈ 230 extra binds.
    assert many_binds <= few_binds + 10, (
        f"session-list SQL cost scales with the caller's accessible total: "
        f"max binds {few_binds} at {_N_FEW} accessible sessions vs "
        f"{many_binds} at {_N_MANY} — page cost must be O(limit), "
        f"independent of how many sessions the user can access"
    )


# ── Queries per request ───────────────────────────────────────────────

_ACTIVE_USER = "active@example.com"
_VIEWER = "viewer@example.com"


def _seed_active_sessions(db_uri: str, count: int, *, title: str = "active") -> list[str]:
    """Seed *count* sessions of one owner, half of them siblings of another."""
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    agent_id = uuid.uuid4().hex
    ids = []
    for index in range(count):
        conv = conv_store.create_conversation(title=f"{title}-{index}", agent_id=agent_id)
        perm_store.grant(_ACTIVE_USER, conv.id, LEVEL_OWNER)
        ids.append(conv.id)
    for source, sibling in zip(ids[::2], ids[1::2], strict=False):
        conv_store.add_new_sibling(source, sibling, user_id=_ACTIVE_USER)
    return ids


def _grant_reads(capture: _SqlCapture) -> list[str]:
    """Statements that read ``session_permissions`` itself, not as another query's filter."""
    return [
        stmt
        for stmt, _ in capture.statements
        if stmt.lstrip().startswith("SELECT session_permissions.")
    ]


def _page_reads(capture: _SqlCapture) -> int:
    """How many times a session page was selected."""
    return sum(
        stmt.startswith("SELECT conversations.id") and "LIMIT" in stmt and "EXISTS" in stmt
        for stmt, _ in capture.statements
    )


async def test_sessions_list_reads_grants_once_per_request(
    acl_client: httpx.AsyncClient, db_uri: str, sql_capture: _SqlCapture
) -> None:
    """Rows, family members and the page cursor share one grant query, for any viewer."""
    ids = _seed_active_sessions(db_uri, 60)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    # One half of a sibling pair: its family stays its owner's business.
    perm_store.grant(_VIEWER, ids[0], LEVEL_READ)

    async def read(user: str, **params: str | int) -> dict[str, Any]:
        perm_store._invalidate_resolve_cache_all()  # Every read here is a cold one.
        sql_capture.statements.clear()
        resp = await acl_client.get(
            "/v1/sessions", params=params, headers={"X-Forwarded-Email": user}
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    page = await read(_ACTIVE_USER, limit=100)
    assert len(_grant_reads(sql_capture)) == 1
    statements = len(sql_capture.statements)
    assert statements <= 16, "\n".join(stmt for stmt, _ in sql_capture.statements)
    rows = {row["id"]: row for row in page["data"]}
    assert set(rows) == set(ids)
    assert rows[ids[1]]["family"]["representative_id"] == ids[0]
    assert {row["permission_level"] for row in page["data"]} == {LEVEL_OWNER}
    assert rows[ids[0]]["shared_with_others"] is True
    assert rows[ids[1]]["shared_with_others"] is False

    shared = await read(_VIEWER, limit=100, expand_families="true")
    assert len(_grant_reads(sql_capture)) == 1
    assert [row["id"] for row in shared["data"]] == [ids[0]]
    assert shared["data"][0]["permission_level"] == LEVEL_READ
    assert shared["data"][0]["owner"] == _ACTIVE_USER
    assert "family" not in shared["data"][0]

    first = await read(_ACTIVE_USER, limit=5, order="asc", expand_families="true")
    assert len(_grant_reads(sql_capture)) == 1
    second = await read(_ACTIVE_USER, limit=5, order="asc", after=first["last_id"])
    assert len(_grant_reads(sql_capture)) == 1
    assert [row["id"] for row in second["data"]] == ids[5:10]


async def test_sessions_list_burst_shares_loads_and_leaves_the_loop_free(
    acl_client: httpx.AsyncClient, db_uri: str, sql_capture: _SqlCapture
) -> None:
    """Readers arriving while sessions change share one next load instead of one each.

    The first page query is held open. Each further reader follows a write, so
    none may reuse that load; all of them must still cost one more, and the
    event loop must keep serving other requests meanwhile.
    """
    ids = _seed_active_sessions(db_uri, 50)
    engine = get_or_create_engine(db_uri)
    held, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    query_threads: set[int] = set()

    def hold_first_page(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.startswith("SELECT conversations.id") and "LIMIT" in statement:
            query_threads.add(threading.get_ident())
            if not held.is_set():
                held.set()
                assert release.wait(30)

    async def read() -> set[str]:
        resp = await acl_client.get(
            "/v1/sessions", params={"limit": 100}, headers={"X-Forwarded-Email": _ACTIVE_USER}
        )
        assert resp.status_code == 200, resp.text
        return {row["id"] for row in resp.json()["data"]}

    event.listen(engine, "before_cursor_execute", hold_first_page)
    try:
        first = asyncio.create_task(read())
        assert await asyncio.to_thread(held.wait, 30)
        readers: list[tuple[set[str], asyncio.Task[set[str]]]] = []
        for index in range(28):
            new = await asyncio.to_thread(
                _seed_active_sessions, db_uri, 1, title=f"during-load-{index}"
            )
            ids += new
            readers.append((set(ids), asyncio.create_task(read())))
            # Served while the load is held: nothing blocks the loop.
            assert (await acl_client.get("/v1/info")).status_code == 200
        release.set()
        await first
        for existing, reader in readers:
            # Each reader sees every session that existed when it asked.
            assert await reader >= existing
    finally:
        release.set()
        event.remove(engine, "before_cursor_execute", hold_first_page)
    # The held load, and one more for all 28 readers.
    assert _page_reads(sql_capture) == 2
    assert loop_thread not in query_threads


async def test_session_list_tool_reads_open_prompts_in_bounded_queries(
    acl_app: FastAPI, db_uri: str, sql_capture: _SqlCapture
) -> None:
    """``sys_session_list`` costs the same for 5 waiting sessions as for 60.

    Every session holds an open prompt, one of them only through a sub-agent.
    """
    pending_elicitations.reset_for_tests()
    conv_store = SqlAlchemyConversationStore(db_uri)
    requests: list[str] = []

    async def count_request(request: httpx.Request) -> None:
        requests.append(request.url.path)

    def ask(session_id: str, name: str) -> None:
        pending_elicitations.record_publish(
            session_id,
            {
                "type": "response.elicitation_request",
                "elicitation_id": name,
                "params": {"message": f"Approve {name}?"},
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=acl_app),
        base_url="http://test",
        headers={"X-Forwarded-Email": _ACTIVE_USER},
        event_hooks={"request": [count_request]},
    ) as client:

        async def list_waiting(caller: str) -> tuple[dict[str, Any], int, list[str]]:
            sql_capture.statements.clear()
            requests.clear()
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_list",
                    arguments=json.dumps(
                        {
                            "active_only": True,
                            "include_pending_elicitations": True,
                            "limit": 100,
                        }
                    ),
                    server_client=client,
                    conversation_id=caller,
                )
            )
            rows = {row["session_id"]: row for row in result["sessions"]}
            # Asking persists each prompt in the background; those statements are not the tool's.
            reads = [
                stmt
                for stmt, _ in sql_capture.statements
                if stmt.lstrip().startswith("SELECT") and "session_subscriptions" not in stmt
            ]
            return rows, len(reads), list(requests)

        try:
            few = _seed_active_sessions(db_uri, 5)
            child = conv_store.create_conversation(
                kind="sub_agent", title="child", parent_conversation_id=few[0]
            )
            ask(child.id, "child")
            for session_id in few:
                ask(session_id, session_id)
            rows, few_statements, few_requests = await list_waiting(few[0])
            assert set(rows) == set(few)

            many = few + _seed_active_sessions(db_uri, 55, title="more")
            for session_id in many[5:]:
                ask(session_id, session_id)
            rows, many_statements, many_requests = await list_waiting(few[0])
        finally:
            pending_elicitations.reset_for_tests()

    assert set(rows) == set(many)
    for session_id in many[1:]:
        assert rows[session_id]["pending_elicitations"] == [
            {"elicitation_id": session_id, "prompt": f"Approve {session_id}?"}
        ]
    assert rows[few[0]]["pending_elicitations"][1] == {
        "elicitation_id": "child",
        "prompt": "Approve child?",
        "session_id": child.id,
    }
    assert many_requests == few_requests
    assert many_requests.count("/v1/sessions/pending-elicitations") == 1
    assert many_statements <= few_statements


async def test_pending_elicitations_batch_hides_unreadable_sessions(
    acl_client: httpx.AsyncClient, db_uri: str
) -> None:
    """The batch read answers only for sessions the caller may read."""
    shared, private = _seed_active_sessions(db_uri, 2)
    SqlAlchemyPermissionStore(db_uri).grant(_VIEWER, shared, LEVEL_READ)
    pending_elicitations.reset_for_tests()
    try:
        for session_id in (shared, private):
            pending_elicitations.record_publish(
                session_id,
                {"type": "response.elicitation_request", "elicitation_id": session_id},
            )
        body = {"session_ids": [shared, private, uuid.uuid4().hex]}
        path = "/v1/sessions/pending-elicitations"
        answers = {
            user: (await acl_client.post(path, json=body, headers={"X-Forwarded-Email": user}))
            .json()["pending_elicitations"]
            .keys()
            for user in (_ACTIVE_USER, _VIEWER, "stranger@example.com")
        }
        anonymous = await acl_client.post(path, json=body)
    finally:
        pending_elicitations.reset_for_tests()
    assert answers[_ACTIVE_USER] == {shared, private}
    assert answers[_VIEWER] == {shared}
    assert not answers["stranger@example.com"]
    assert anonymous.status_code == 401


async def test_pending_elicitation_batch_agrees_with_one_snapshot_per_session(db_uri: str) -> None:
    """Nested sessions asked about together each get the prompts their own snapshot lists."""
    store = SqlAlchemyConversationStore(db_uri)

    def create(parent_id: str | None = None) -> str:
        kind = "default" if parent_id is None else "sub_agent"
        return store.create_conversation(kind=kind, parent_conversation_id=parent_id).id

    root, other_root = create(), create()
    child = create(root)
    grandchild = create(child)
    archived = create(root)
    under_archived = create(archived)
    store.update_conversation(archived, archived=True)
    session_ids = [root, child, grandchild, archived, under_archived, other_root]

    pending_elicitations.reset_for_tests()
    try:
        for session_id, name in (
            (root, "root"),
            (child, "child"),
            (child, "root"),  # The same prompt mirrored: listed once on the root.
            (grandchild, "grandchild"),
            (under_archived, "under-archived"),
        ):
            pending_elicitations.record_publish(
                session_id,
                {
                    "type": "response.elicitation_request",
                    "elicitation_id": name,
                    "params": {"message": name},
                },
            )
        conversations = list(store.get_conversations(session_ids).values())
        batch = _pending_elicitation_snapshots(store, conversations)
        assert batch == {
            conv.id: _pending_elicitation_snapshot_for_session(store, conv)
            for conv in conversations
        }
    finally:
        pending_elicitations.reset_for_tests()
    assert {sid: [prompt["elicitation_id"] for prompt in batch[sid]] for sid in session_ids} == {
        root: ["root", "child", "grandchild"],
        child: ["child", "root", "grandchild"],
        grandchild: ["grandchild"],
        archived: ["under-archived"],
        under_archived: ["under-archived"],
        other_root: [],
    }
