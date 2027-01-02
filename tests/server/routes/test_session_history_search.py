"""Tests for server-side session history filtering, search-history route, and MCP tool dispatch."""

from __future__ import annotations

import json
from typing import Literal

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.conversation import (
    MessageData,
    NewConversationItem,
)
from omnigent.native.unprompted_tools import UNPROMPTED_OMNIGENT_TOOLS
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    _NATIVE_RELAY_BUILTIN_TOOLS,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.tools.manager import ToolManager
from tests.server.helpers import create_test_agent
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client

pytestmark = pytest.mark.usefixtures("no_hot_read_cache")


def _msg(
    role: Literal["user", "assistant"],
    text: str,
    *,
    created_by: str | None = None,
    sender_session_id: str | None = None,
    is_meta: bool = False,
) -> NewConversationItem:
    content_type = "output_text" if role == "assistant" else "input_text"
    return NewConversationItem(
        type="message",
        response_id="resp_test",
        created_by=created_by,
        data=MessageData(
            role=role,
            agent="assistant" if role == "assistant" else None,
            content=[{"type": content_type, "text": text}],
            sender_session_id=sender_session_id,
            is_meta=is_meta,
        ),
    )


def _seed_session(
    db_uri: str,
    agent_id: str,
    owner: str,
    *,
    title: str,
    project_id: str | None = None,
    parent_conversation_id: str | None = None,
    side_chat_parent_id: str | None = None,
    labels: dict[str, str] | None = None,
    readers: tuple[str, ...] = (),
) -> str:
    store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    conv = store.create_conversation(
        agent_id=agent_id,
        title=title,
        project_id=project_id,
        parent_conversation_id=parent_conversation_id,
        side_chat_parent_id=side_chat_parent_id,
        labels=labels,
    )
    perms.grant(owner, conv.id, LEVEL_OWNER)
    for reader in readers:
        perms.grant(reader, conv.id, LEVEL_READ)
    return conv.id


def _set_item_created_at(db_uri: str, item_id: str, ts: int) -> None:
    from sqlalchemy import update

    from omnigent.stores.conversation_store.sqlalchemy_store import SqlConversationItem

    store = SqlAlchemyConversationStore(db_uri)
    with store._conv_session("test_set_created_at") as sess:
        sess.execute(
            update(SqlConversationItem)
            .where(SqlConversationItem.id == item_id)
            .values(created_at=ts)
        )
        sess.commit()


def test_sys_session_search_history_tool_registration() -> None:
    """sys_session_search_history is registered alongside sys_session_get_history."""
    assert "sys_session_search_history" in UNPROMPTED_OMNIGENT_TOOLS
    assert "sys_session_search_history" in _NATIVE_RELAY_BUILTIN_TOOLS
    assert should_dispatch_locally("sys_session_search_history") is True

    spec = AgentSpec(spec_version=1, name="test-agent")
    names = {
        s["function"]["name"]
        for s in ToolManager(spec, os_env_schema_only=True).get_tool_schemas()
    }
    assert "sys_session_get_history" in names
    assert "sys_session_search_history" in names


@pytest.mark.asyncio
async def test_session_items_server_side_filters(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """GET /v1/sessions/{id}/items filters by origin, exclude_origins, role, query, since/until."""
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    session_id = _seed_session(db_uri, agent_id, ALICE, title="Filter Test")
    store = SqlAlchemyConversationStore(db_uri)

    items = store.append(
        session_id,
        [
            _msg("user", "Human asks about AlphaDeploy", created_by=ALICE),
            _msg("assistant", "Assistant replies about AlphaDeploy"),
            _msg(
                "user",
                "[Message from session conv_other] peer note about AlphaDeploy",
                created_by=ALICE,
                sender_session_id="conv_other",
            ),
            _msg("user", "System meta notice about AlphaDeploy", is_meta=True),
            _msg("user", "Human follow-up on BetaRelease", created_by=ALICE),
        ],
    )
    for idx, item in enumerate(items):
        _set_item_created_at(db_uri, item.id, 1_700_000_000 + idx * 100)

    # Filter by origin=human
    resp = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"origin": "human"},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert [it["id"] for it in resp.json()["data"]] == [items[0].id, items[4].id]

    # Filter by exclude_origins=system,session
    resp = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"exclude_origins": "system,session"},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert [it["id"] for it in resp.json()["data"]] == [items[0].id, items[1].id, items[4].id]

    # Filter by role=assistant
    resp = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"role": "assistant"},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert [it["id"] for it in resp.json()["data"]] == [items[1].id]

    # Filter by case-insensitive query + origin
    resp = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"origin": "human", "query": "betarelease"},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert [it["id"] for it in resp.json()["data"]] == [items[4].id]

    # Filter by since / until timestamp window
    resp = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"since": 1_700_000_100, "until": 1_700_000_250},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert [it["id"] for it in resp.json()["data"]] == [items[1].id, items[2].id]

    # Invalid origin value returns 422
    bad = await multi_user_client.get(
        f"/v1/sessions/{session_id}/items",
        params={"origin": "bogus"},
        headers=_as_user(ALICE),
    )
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_search_history_multi_session_project_and_auth_isolation(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """search-history searches single/project/all readable sessions and isolates callers."""
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]

    proj_resp = await multi_user_client.post(
        "/v1/projects", json={"name": "AlphaProject"}, headers=_as_user(ALICE)
    )
    assert proj_resp.status_code in (200, 201)
    project_id = proj_resp.json()["id"]

    alice_proj_sid = _seed_session(
        db_uri, agent_id, ALICE, title="Alice Project Session", project_id=project_id
    )
    alice_private_sid = _seed_session(db_uri, agent_id, ALICE, title="Alice Private Session")
    shared_sid = _seed_session(db_uri, agent_id, ALICE, title="Shared Session", readers=(BOB,))
    bob_private_sid = _seed_session(db_uri, agent_id, BOB, title="Bob Private Session")

    store = SqlAlchemyConversationStore(db_uri)
    a_items = store.append(
        alice_proj_sid,
        [
            _msg("user", "Before context line", created_by=ALICE),
            _msg("user", "Deploy canaryToken in project", created_by=ALICE),
            _msg("assistant", "After context line"),
        ],
    )
    store.append(
        alice_private_sid,
        [_msg("user", "Secret canaryToken only for Alice", created_by=ALICE)],
    )
    store.append(
        shared_sid,
        [_msg("user", "Shared canaryToken readable by Bob", created_by=ALICE)],
    )
    store.append(
        bob_private_sid,
        [_msg("user", "Bob private canaryToken", created_by=BOB)],
    )

    # 1. Project-scoped search for Alice returns only the project session hit.
    proj_hits = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"project_id": project_id, "query": "canarytoken", "origin": "human"},
        headers=_as_user(ALICE),
    )
    assert proj_hits.status_code == 200
    body = proj_hits.json()
    assert len(body["data"]) == 1
    hit = body["data"][0]
    assert hit["conversation_id"] == alice_proj_sid
    assert hit["conversation_title"] == "Alice Project Session"
    assert hit["item_id"] == a_items[1].id
    assert hit["origin"] == "human"
    assert hit["role"] == "user"
    assert "canaryToken" in hit["snippet"]

    # Cursor round-trip: fetch surrounding context using hit["item_id"].
    before_ctx = await multi_user_client.get(
        f"/v1/sessions/{alice_proj_sid}/items",
        params={"before": hit["item_id"], "limit": 5},
        headers=_as_user(ALICE),
    )
    assert [it["id"] for it in before_ctx.json()["data"]] == [a_items[0].id]
    after_ctx = await multi_user_client.get(
        f"/v1/sessions/{alice_proj_sid}/items",
        params={"after": hit["item_id"], "limit": 5},
        headers=_as_user(ALICE),
    )
    assert [it["id"] for it in after_ctx.json()["data"]] == [a_items[2].id]

    # 2. Multi-session search for Bob returns ONLY Bob's own + shared session.
    bob_all = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "canaryToken"},
        headers=_as_user(BOB),
    )
    assert bob_all.status_code == 200
    bob_conv_ids = {h["conversation_id"] for h in bob_all.json()["data"]}
    assert bob_conv_ids == {shared_sid, bob_private_sid}
    assert alice_private_sid not in bob_conv_ids
    assert alice_proj_sid not in bob_conv_ids

    # 3. Bob cannot discover Alice's private session via conversation_id (404 hides existence).
    bob_direct = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"conversation_id": alice_private_sid, "query": "canaryToken"},
        headers=_as_user(BOB),
    )
    assert bob_direct.status_code == 404

    # 4. Bob cannot discover Alice's project sessions via project_id (returns empty).
    bob_proj = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"project_id": project_id, "query": "canaryToken"},
        headers=_as_user(BOB),
    )
    assert bob_proj.status_code == 200
    assert bob_proj.json()["data"] == []

    # 5. Unauthenticated multi-session search fails closed with 401.
    unauth = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "canaryToken"},
    )
    assert unauth.status_code == 401


@pytest.mark.asyncio
async def test_search_history_respects_agent_session_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """A Factory-scoped caller cannot discover sessions outside its project via search-history."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from tests.server.integration.test_sessions_attribution import _bind_runner

    multi_user_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]

    p1 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OwnProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    p2 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OtherProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        p1, actor_user_id=ALICE, changes={"enabled": True}
    )

    caller_sid = _seed_session(db_uri, agent_id, ALICE, title="Caller", project_id=p1)
    same_proj_sid = _seed_session(db_uri, agent_id, ALICE, title="SameProj", project_id=p1)
    other_proj_sid = _seed_session(db_uri, agent_id, ALICE, title="OtherProj", project_id=p2)

    store = SqlAlchemyConversationStore(db_uri)
    store.append(same_proj_sid, [_msg("user", "ScopedNeedle in own project", created_by=ALICE)])
    store.append(other_proj_sid, [_msg("user", "ScopedNeedle in other project", created_by=ALICE)])

    scoped_headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, caller_sid),
        ORCHESTRATION_SOURCE_HEADER: caller_sid,
    }

    # Multi-session search only returns own-project session.
    resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "ScopedNeedle"},
        headers=scoped_headers,
    )
    assert resp.status_code == 200
    assert [h["conversation_id"] for h in resp.json()["data"]] == [same_proj_sid]

    # Direct conversation_id lookup for out-of-scope session is denied (404).
    direct = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"conversation_id": other_proj_sid, "query": "ScopedNeedle"},
        headers=scoped_headers,
    )
    assert direct.status_code == 404


@pytest.mark.asyncio
async def test_runner_dispatch_get_history_filters_and_search_history(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Runner dispatch forwards filters on sys_session_get_history and calls search-history."""
    app = multi_user_app
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    alice_sid = _seed_session(db_uri, agent_id, ALICE, title="Runner History Session")
    bob_sid = _seed_session(db_uri, agent_id, BOB, title="Bob Secret Session")

    store = SqlAlchemyConversationStore(db_uri)
    store.append(
        alice_sid,
        [
            _msg("user", "Human asks about DispatchToken", created_by=ALICE),
            _msg("user", "System ping about DispatchToken", is_meta=True),
        ],
    )
    store.append(bob_sid, [_msg("user", "Bob DispatchToken", created_by=BOB)])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers=_as_user(ALICE),
    ) as alice_client:
        hist_raw = await execute_tool(
            tool_name="sys_session_get_history",
            arguments=json.dumps(
                {
                    "conversation_id": alice_sid,
                    "origin": "human",
                    "query": "dispatchtoken",
                }
            ),
            server_client=alice_client,
            conversation_id=alice_sid,
        )
        hist = json.loads(hist_raw)
        assert len(hist["items"]) == 1
        assert hist["items"][0]["origin"] == "human"
        assert "DispatchToken" in hist["items"][0]["text"]

        search_raw = await execute_tool(
            tool_name="sys_session_search_history",
            arguments=json.dumps({"query": "DispatchToken", "exclude_origins": ["system"]}),
            server_client=alice_client,
            conversation_id=alice_sid,
        )
        searched = json.loads(search_raw)
        assert len(searched["data"]) == 1
        assert searched["data"][0]["conversation_id"] == alice_sid

        denied_raw = await execute_tool(
            tool_name="sys_session_search_history",
            arguments=json.dumps({"conversation_id": bob_sid, "query": "DispatchToken"}),
            server_client=alice_client,
            conversation_id=alice_sid,
        )
        assert json.loads(denied_raw)["error"] == "session_not_found"


@pytest.mark.asyncio
async def test_filtered_list_items_sparse_scan_pushdown_and_resumable_cursor(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: filtered list_items pushes SQL filters and returns a resumable cursor on budget hit."""
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    session_id = _seed_session(db_uri, agent_id, ALICE, title="Sparse Scan Session")
    store = SqlAlchemyConversationStore(db_uri)

    # 1. SQL role pushdown finds a user message past a tiny raw-row budget (budget=2).
    role_items = store.append(
        session_id,
        [
            _msg("assistant", "Assistant noise 1"),
            _msg("assistant", "Assistant noise 2"),
            _msg("user", "Target user message", created_by=ALICE),
        ],
    )
    monkeypatch.setattr(store_mod, "bounded_store_reads_enabled", lambda: True)
    monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_RAW_ROWS_PER_CALL", 2)

    role_page = store.list_items(session_id, limit=1, order="asc", role="user")
    assert [it.id for it in role_page.data] == [role_items[2].id]
    assert role_page.has_more is False

    # 2. When Python-only origin filtering hits the raw-row budget before a later match,
    # list_items must return has_more=True and a resumable last_id cursor.
    origin_sid = _seed_session(db_uri, agent_id, ALICE, title="Origin Budget Session")
    origin_items = store.append(
        origin_sid,
        [
            _msg("user", "Meta noise 1", created_by=ALICE, is_meta=True),
            _msg("user", "Meta noise 2", created_by=ALICE, is_meta=True),
            _msg("user", "Actual human message", created_by=ALICE),
        ],
    )

    page1 = store.list_items(origin_sid, limit=1, order="asc", origin="human")
    assert page1.data == []
    assert page1.has_more is True
    assert page1.last_id == origin_items[1].id

    page2 = store.list_items(origin_sid, limit=1, order="asc", origin="human", after=page1.last_id)
    assert [it.id for it in page2.data] == [origin_items[2].id]
    assert page2.has_more is False


@pytest.mark.asyncio
async def test_search_history_multi_session_paging_truncation_and_project_order(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F2: multi-session search pages candidates, flags truncation, and sorts project sessions."""
    from omnigent.server.routes.sessions import routes_items
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    sid1 = _seed_session(db_uri, agent_id, ALICE, title="First Readable")
    sid2 = _seed_session(db_uri, agent_id, ALICE, title="Second Readable")
    store = SqlAlchemyConversationStore(db_uri)
    store.append(sid1, [_msg("user", "MultiPageNeedle in session 1", created_by=ALICE)])
    store.append(sid2, [_msg("user", "MultiPageNeedle in session 2", created_by=ALICE)])

    # With candidate page size reduced to 1, both readable sessions are still searched.
    monkeypatch.setattr(routes_items, "_SEARCH_HISTORY_CANDIDATE_CAP", 1)
    resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "MultiPageNeedle"},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert {h["conversation_id"] for h in body["data"]} == {sid1, sid2}
    assert body["truncated"] is False

    # When the overall candidate ceiling stops enumeration early, truncated=True is reported.
    monkeypatch.setattr(routes_items, "_SEARCH_HISTORY_MAX_CANDIDATES", 1)
    capped = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "MultiPageNeedle"},
        headers=_as_user(ALICE),
    )
    assert capped.status_code == 200
    capped_body = capped.json()
    assert len(capped_body["data"]) == 1
    assert capped_body["truncated"] is True

    # Project selection filters archived and sorts by updated_at DESC before applying limit.
    proj_resp = await multi_user_client.post(
        "/v1/projects", json={"name": "ArchivedFilterProj"}, headers=_as_user(ALICE)
    )
    assert proj_resp.status_code in (200, 201)
    project_id = proj_resp.json()["id"]
    archived_sid = _seed_session(
        db_uri, agent_id, ALICE, title="Archived Project Session", project_id=project_id
    )
    active_sid = _seed_session(
        db_uri, agent_id, ALICE, title="Active Project Session", project_id=project_id
    )
    store.update_conversation(archived_sid, archived=True)
    monkeypatch.setattr(store_mod, "_PROJECT_CANDIDATE_PAGE_SIZE", 1)
    project_convs = store.list_conversations_by_project_id(
        project_id, include_archived=False, limit=1
    )
    assert [c.id for c in project_convs] == [active_sid]


@pytest.mark.asyncio
async def test_search_history_timeout_on_slow_empty_query_and_candidate_selection(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3: a slow SELECT returning 0 rows and slow candidate selection report truncated=True."""
    import time

    from sqlalchemy import event

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    empty_sid = _seed_session(db_uri, agent_id, ALICE, title="Empty Slow Session")
    store = SqlAlchemyConversationStore(db_uri)

    # 1. Delaying the item SELECT beyond timeout_s on an empty DB reports timed_out=True.
    def _delay_items_select(
        _conn: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if "conversation_items" in statement and statement.lstrip().upper().startswith("SELECT"):
            time.sleep(0.15)

    event.listen(store._conv_engine, "before_cursor_execute", _delay_items_select)
    try:
        hits, has_more, timed_out = store.search_history_items(
            [empty_sid], query="nothing", timeout_s=0.05
        )
    finally:
        event.remove(store._conv_engine, "before_cursor_execute", _delay_items_select)
    assert hits == []
    assert has_more is False
    assert timed_out is True

    # 2. Candidate selection time counts against timeout_s and reports truncated=True.
    orig_list = SqlAlchemyConversationStore.list_conversations

    def _slow_list(self: SqlAlchemyConversationStore, *args: object, **kwargs: object) -> object:
        time.sleep(0.12)
        return orig_list(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", _slow_list)
    resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "anything", "timeout_s": 0.05},
        headers=_as_user(ALICE),
    )
    assert resp.status_code == 200
    assert resp.json() == {"data": [], "has_more": False, "truncated": True}


@pytest.mark.asyncio
async def test_in_process_get_history_preserves_sparse_scan_cursor(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-2 F1: in-process sys_session_get_history propagates last_id when items is empty."""
    from omnigent.stores.conversation_store import sqlalchemy_store as store_mod
    from omnigent.tools.base import ToolContext
    from omnigent.tools.builtins.spawn import SysSessionGetHistoryTool

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(agent_id=agent_id, title="Parent")
    child = store.create_conversation(
        agent_id=agent_id,
        title="worker:Child",
        parent_conversation_id=parent.id,
    )
    origin_items = store.append(
        child.id,
        [
            _msg("user", "Meta noise 1", created_by=ALICE, is_meta=True),
            _msg("user", "Meta noise 2", created_by=ALICE, is_meta=True),
            _msg("user", "Actual human message", created_by=ALICE),
        ],
    )

    monkeypatch.setattr("omnigent.runtime.get_conversation_store", lambda: store)
    monkeypatch.setattr(store_mod, "bounded_store_reads_enabled", lambda: True)
    monkeypatch.setattr(store_mod, "_LIST_ITEMS_MAX_RAW_ROWS_PER_CALL", 2)

    ctx = ToolContext(
        task_id="task_placeholder",
        agent_id=agent_id,
        conversation_id=parent.id,
    )
    tool = SysSessionGetHistoryTool()
    page1 = json.loads(
        tool.invoke(
            json.dumps(
                {
                    "conversation_id": child.id,
                    "order": "asc",
                    "origin": "human",
                    "tail_items": 1,
                }
            ),
            ctx,
        )
    )
    assert page1["items"] == []
    assert page1["has_more"] is True
    assert page1["last_id"] == origin_items[1].id

    page2 = json.loads(
        tool.invoke(
            json.dumps(
                {
                    "conversation_id": child.id,
                    "order": "asc",
                    "origin": "human",
                    "tail_items": 1,
                    "after": page1["last_id"],
                }
            ),
            ctx,
        )
    )
    assert [item["id"] for item in page2["items"]] == [origin_items[2].id]
    assert page2["has_more"] is False


@pytest.mark.asyncio
async def test_search_history_factory_scope_filters_before_candidate_cap(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-2 F2: out-of-scope project sessions never trigger truncated=True."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.routes.sessions import routes_items
    from tests.server.integration.test_sessions_attribution import _bind_runner

    multi_user_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    monkeypatch.setattr(routes_items, "_SEARCH_HISTORY_MAX_CANDIDATES", 1)
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]

    p1 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OwnScopedProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    p2 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OtherScopedProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        p1, actor_user_id=ALICE, changes={"enabled": True}
    )

    caller_sid = _seed_session(db_uri, agent_id, ALICE, title="ScopedCaller", project_id=p1)
    scoped_headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, caller_sid),
        ORCHESTRATION_SOURCE_HEADER: caller_sid,
    }

    before_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"project_id": p2, "query": "HiddenNeedle"},
        headers=scoped_headers,
    )
    assert before_resp.status_code == 200
    assert before_resp.json() == {"data": [], "has_more": False, "truncated": False}

    store = SqlAlchemyConversationStore(db_uri)
    for idx in range(2):
        other_sid = _seed_session(db_uri, agent_id, ALICE, title=f"Other {idx}", project_id=p2)
        store.append(other_sid, [_msg("user", "HiddenNeedle", created_by=ALICE)])

    after_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"project_id": p2, "query": "HiddenNeedle"},
        headers=scoped_headers,
    )
    assert after_resp.status_code == 200
    assert after_resp.json() == before_resp.json()


@pytest.mark.asyncio
async def test_search_history_factory_all_session_exact_cap_ignores_hidden_pages(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-3 F2: hidden older pages past exact visible cap do not flip truncated=True."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.routes.sessions import routes_items
    from tests.server.integration.test_sessions_attribution import _bind_runner

    multi_user_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    monkeypatch.setattr(routes_items, "_SEARCH_HISTORY_CANDIDATE_CAP", 1)
    monkeypatch.setattr(routes_items, "_SEARCH_HISTORY_MAX_CANDIDATES", 1)
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]

    p1 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OwnAllScopedProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    p2 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "OtherAllScopedProj"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        p1, actor_user_id=ALICE, changes={"enabled": True}
    )

    caller_sid = _seed_session(db_uri, agent_id, ALICE, title="AllScopedCaller", project_id=p1)
    store = SqlAlchemyConversationStore(db_uri)
    scoped_headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, caller_sid),
        ORCHESTRATION_SOURCE_HEADER: caller_sid,
    }

    # Track DB page reads and simulate an older continuation page consuming the entire budget.
    orig_list = SqlAlchemyConversationStore.list_conversations
    orig_monotonic = routes_items.time.monotonic
    clock_offset = 0.0
    list_calls: list[tuple[str | None, object]] = []

    def _counting_list(
        self: SqlAlchemyConversationStore, *args: object, **kwargs: object
    ) -> object:
        nonlocal clock_offset
        after_arg = kwargs.get("after")
        list_calls.append(
            (after_arg if isinstance(after_arg, str) else None, kwargs.get("project_ids"))
        )
        if after_arg is not None:
            clock_offset += 100.0
        return orig_list(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", _counting_list)
    monkeypatch.setattr(routes_items.time, "monotonic", lambda: orig_monotonic() + clock_offset)

    # Empty project_ids short-circuits immediately without querying or paginating.
    assert store.list_conversations(kind="any", project_ids=[]).data == []
    list_calls.clear()

    before_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "HiddenAllNeedle", "timeout_s": 5.0},
        headers=scoped_headers,
    )
    assert before_resp.status_code == 200
    assert before_resp.json() == {"data": [], "has_more": False, "truncated": False}
    assert list_calls == [(None, [p1])]
    assert clock_offset == 0.0

    # Add two older out-of-scope sessions on subsequent pages; caller_sid stays newest.
    from sqlalchemy import update

    from omnigent.stores.conversation_store.sqlalchemy_store import SqlConversation

    for idx in range(2):
        other_sid = _seed_session(db_uri, agent_id, ALICE, title=f"HiddenOld {idx}", project_id=p2)
        store.append(other_sid, [_msg("user", "HiddenAllNeedle", created_by=ALICE)])
        with store._conv_session("test_set_older_updated_at") as sess:
            sess.execute(
                update(SqlConversation)
                .where(SqlConversation.id == other_sid)
                .values(updated_at=1_600_000_000 + idx)
            )
            sess.commit()

    list_calls.clear()
    after_hidden_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "HiddenAllNeedle", "timeout_s": 5.0},
        headers=scoped_headers,
    )
    assert after_hidden_resp.status_code == 200
    assert after_hidden_resp.json() == before_resp.json()
    assert list_calls == [(None, [p1])]
    assert clock_offset == 0.0

    # Adding a second in-scope session exceeds cap (cap + 1 visible) and sets truncated=True.
    visible_sid = _seed_session(db_uri, agent_id, ALICE, title="SecondVisible", project_id=p1)
    with store._conv_session("test_set_second_visible_updated_at") as sess:
        sess.execute(
            update(SqlConversation)
            .where(SqlConversation.id == visible_sid)
            .values(updated_at=1_500_000_000)
        )
        sess.commit()

    monkeypatch.setattr(routes_items.time, "monotonic", orig_monotonic)
    list_calls.clear()
    after_visible_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "HiddenAllNeedle", "timeout_s": 5.0},
        headers=scoped_headers,
    )
    assert after_visible_resp.status_code == 200
    assert after_visible_resp.json() == {"data": [], "has_more": False, "truncated": True}


@pytest.mark.asyncio
async def test_search_history_factory_all_session_includes_unfiled_lineage(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-6 F5: all-session Factory search includes unfiled descendants of allowed roots."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.agent_session_scope import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.routes.sessions import routes_items
    from tests.server.integration.test_sessions_attribution import _bind_runner

    multi_user_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    p1 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "LineageAllowed"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    p2 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "LineageHidden"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        p1, actor_user_id=ALICE, changes={"enabled": True}
    )

    store = SqlAlchemyConversationStore(db_uri)
    caller_sid = _seed_session(db_uri, agent_id, ALICE, title="AllowedRoot", project_id=p1)
    unfiled_child = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledChild",
        project_id=None,
        parent_conversation_id=caller_sid,
    )
    unfiled_grandchild = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledGrandchild",
        project_id=None,
        parent_conversation_id=unfiled_child,
    )
    store.append(unfiled_child, [_msg("user", "LineageNeedle child", created_by=ALICE)])
    store.append(unfiled_grandchild, [_msg("user", "LineageNeedle grandchild", created_by=ALICE)])

    # Foreign root, unfiled child of foreign root, and foreign-filed child under allowed root
    # (plus its unfiled grandchild) must all stay excluded in SQL.
    foreign_root = _seed_session(db_uri, agent_id, ALICE, title="ForeignRoot", project_id=p2)
    foreign_unfiled_child = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="ForeignUnfiledChild",
        project_id=None,
        parent_conversation_id=foreign_root,
    )
    refiled_child = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="RefiledForeignChild",
        project_id=p2,
        parent_conversation_id=caller_sid,
    )
    refiled_grandchild = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="RefiledForeignGrandchild",
        project_id=None,
        parent_conversation_id=refiled_child,
    )
    for hidden_sid in (foreign_root, foreign_unfiled_child, refiled_child, refiled_grandchild):
        store.append(hidden_sid, [_msg("user", "LineageNeedle hidden", created_by=ALICE)])

    scoped_headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, caller_sid),
        ORCHESTRATION_SOURCE_HEADER: caller_sid,
    }

    # Single-session search sees the unfiled child and grandchild.
    for expected_sid in (unfiled_child, unfiled_grandchild):
        single = await multi_user_client.get(
            "/v1/sessions/search-history",
            params={"conversation_id": expected_sid, "query": "LineageNeedle"},
            headers=scoped_headers,
        )
        assert single.status_code == 200
        assert [row["conversation_id"] for row in single.json()["data"]] == [expected_sid]

    # All-session search matches both unfiled descendants with a single SQL page read
    # and zero clock advance (preserving F2 SQL pushdown).
    orig_list = SqlAlchemyConversationStore.list_conversations
    orig_monotonic = routes_items.time.monotonic
    clock_offset = 0.0
    list_calls: list[tuple[str | None, object]] = []

    def _counting_list(
        self: SqlAlchemyConversationStore, *args: object, **kwargs: object
    ) -> object:
        nonlocal clock_offset
        after_arg = kwargs.get("after")
        list_calls.append(
            (after_arg if isinstance(after_arg, str) else None, kwargs.get("project_ids"))
        )
        if after_arg is not None:
            clock_offset += 100.0
        return orig_list(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", _counting_list)
    monkeypatch.setattr(routes_items.time, "monotonic", lambda: orig_monotonic() + clock_offset)

    all_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "LineageNeedle", "timeout_s": 5.0},
        headers=scoped_headers,
    )
    assert all_resp.status_code == 200
    body = all_resp.json()
    assert body["truncated"] is False
    assert body["has_more"] is False
    assert {row["conversation_id"] for row in body["data"]} == {unfiled_child, unfiled_grandchild}
    assert list_calls == [(None, [p1])]
    assert clock_offset == 0.0


@pytest.mark.asyncio
async def test_search_history_factory_all_session_includes_unfiled_side_chat(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-7 F5: all-session Factory search includes unfiled side chats via exact scope rules."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.agent_session_scope import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.routes.sessions import routes_items
    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )
    from tests.server.integration.test_sessions_attribution import _bind_runner

    multi_user_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    p1 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "SideChatAllowed"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    p2 = (
        await multi_user_client.post(
            "/v1/projects", json={"name": "SideChatHidden"}, headers=_as_user(ALICE)
        )
    ).json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        p1, actor_user_id=ALICE, changes={"enabled": True}
    )

    store = SqlAlchemyConversationStore(db_uri)
    caller_sid = _seed_session(db_uri, agent_id, ALICE, title="AllowedRoot", project_id=p1)
    side_chat_col = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatCol",
        project_id=None,
        side_chat_parent_id=caller_sid,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    import uuid

    caller_uuid_dashed_upper = str(uuid.UUID(caller_sid)).upper()
    side_chat_label_only = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatLabelOnly",
        project_id=None,
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: caller_sid},
    )
    side_chat_label_agy_conv = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatLabelAgyConv",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"agy_conv_{caller_sid}",
        },
    )
    side_chat_label_agy_conv_dashed = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatLabelAgyConvDashed",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"agy_conv_{caller_uuid_dashed_upper}",
        },
    )
    side_chat_label_conv = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatLabelConv",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"conv_{caller_sid}",
        },
    )
    nested_under_side_chat = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="NestedUnderSideChat",
        project_id=None,
        side_chat_parent_id=side_chat_col,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    visible_sids = (
        side_chat_col,
        side_chat_label_only,
        side_chat_label_agy_conv,
        side_chat_label_agy_conv_dashed,
        side_chat_label_conv,
        nested_under_side_chat,
    )
    for visible_sid in visible_sids:
        store.append(visible_sid, [_msg("user", "SideChatNeedle visible", created_by=ALICE)])

    foreign_root = _seed_session(db_uri, agent_id, ALICE, title="ForeignRoot", project_id=p2)
    foreign_side_chat = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="ForeignUnfiledSideChat",
        project_id=None,
        side_chat_parent_id=foreign_root,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    refiled_side_chat = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="RefiledForeignSideChat",
        project_id=p2,
        side_chat_parent_id=caller_sid,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    refiled_side_chat_child = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="RefiledForeignSideChatChild",
        project_id=None,
        side_chat_parent_id=refiled_side_chat,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    # Precedence: parent_conversation_id overrides side_chat_parent_id;
    # side_chat_parent_id overrides SIDE_CHAT_SOURCE_LABEL_KEY.
    parent_overrides_side_chat = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="ParentOverridesSideChat",
        project_id=None,
        parent_conversation_id=foreign_root,
        side_chat_parent_id=caller_sid,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    side_chat_overrides_label = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="SideChatOverridesLabel",
        project_id=None,
        side_chat_parent_id=foreign_root,
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: caller_sid},
    )
    side_chat_label_upper_prefix = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatUpperPrefix",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"AGY_CONV_{caller_sid}",
        },
    )
    side_chat_label_unknown_prefix = _seed_session(
        db_uri,
        agent_id,
        ALICE,
        title="UnfiledSideChatUnknownPrefix",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"unknown_{caller_sid}",
        },
    )
    for hidden_sid in (
        foreign_root,
        foreign_side_chat,
        refiled_side_chat,
        refiled_side_chat_child,
        parent_overrides_side_chat,
        side_chat_overrides_label,
        side_chat_label_upper_prefix,
        side_chat_label_unknown_prefix,
    ):
        store.append(hidden_sid, [_msg("user", "SideChatNeedle hidden", created_by=ALICE)])

    scoped_headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, caller_sid),
        ORCHESTRATION_SOURCE_HEADER: caller_sid,
    }

    for expected_sid in visible_sids:
        single = await multi_user_client.get(
            "/v1/sessions/search-history",
            params={"conversation_id": expected_sid, "query": "SideChatNeedle"},
            headers=scoped_headers,
        )
        assert single.status_code == 200
        assert [row["conversation_id"] for row in single.json()["data"]] == [expected_sid]

    orig_list = SqlAlchemyConversationStore.list_conversations
    orig_monotonic = routes_items.time.monotonic
    clock_offset = 0.0
    list_calls: list[tuple[str | None, object]] = []

    def _counting_list(
        self: SqlAlchemyConversationStore, *args: object, **kwargs: object
    ) -> object:
        nonlocal clock_offset
        after_arg = kwargs.get("after")
        list_calls.append(
            (after_arg if isinstance(after_arg, str) else None, kwargs.get("project_ids"))
        )
        if after_arg is not None:
            clock_offset += 100.0
        return orig_list(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", _counting_list)
    monkeypatch.setattr(routes_items.time, "monotonic", lambda: orig_monotonic() + clock_offset)

    all_resp = await multi_user_client.get(
        "/v1/sessions/search-history",
        params={"query": "SideChatNeedle", "timeout_s": 5.0},
        headers=scoped_headers,
    )
    assert all_resp.status_code == 200
    body = all_resp.json()
    assert body["truncated"] is False
    assert body["has_more"] is False
    assert {row["conversation_id"] for row in body["data"]} == set(visible_sids)
    assert list_calls == [(None, [p1])]
    assert clock_offset == 0.0


def test_list_conversations_project_ids_side_chat_lineage_split_db(tmp_path: object) -> None:
    """Pass-7 F5: split-DB BFS matches single-DB CTE for side-chat lineage and precedence."""
    from pathlib import Path

    from omnigent.stores.conversation_store import (
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    assert isinstance(tmp_path, Path)
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path}/omnigent.db",
        f"sqlite:///{tmp_path}/conversations.db",
    )
    allowed_project = "a" * 32
    foreign_project = "b" * 32

    allowed_root = store.create_conversation(title="AllowedRoot", project_id=allowed_project).id
    foreign_root = store.create_conversation(title="ForeignRoot", project_id=foreign_project).id

    side_chat_col = store.create_conversation(
        title="SideChatCol",
        project_id=None,
        side_chat_parent_id=allowed_root,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    ).id
    import uuid

    allowed_root_dashed_upper = str(uuid.UUID(allowed_root)).upper()
    side_chat_label = store.create_conversation(
        title="SideChatLabel",
        project_id=None,
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: allowed_root},
    ).id
    side_chat_label_agy_conv = store.create_conversation(
        title="SideChatLabelAgyConv",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"agy_conv_{allowed_root}",
        },
    ).id
    side_chat_label_agy_conv_dashed = store.create_conversation(
        title="SideChatLabelAgyConvDashed",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"agy_conv_{allowed_root_dashed_upper}",
        },
    ).id
    side_chat_label_conv = store.create_conversation(
        title="SideChatLabelConv",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"conv_{allowed_root}",
        },
    ).id
    nested_side_chat = store.create_conversation(
        title="NestedSideChat",
        project_id=None,
        side_chat_parent_id=side_chat_col,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    ).id

    store.create_conversation(
        title="ForeignSideChat",
        project_id=None,
        side_chat_parent_id=foreign_root,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    refiled_side_chat = store.create_conversation(
        title="RefiledSideChat",
        project_id=foreign_project,
        side_chat_parent_id=allowed_root,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    ).id
    store.create_conversation(
        title="RefiledSideChatChild",
        project_id=None,
        side_chat_parent_id=refiled_side_chat,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    store.create_conversation(
        title="ParentOverridesSideChat",
        project_id=None,
        parent_conversation_id=foreign_root,
        side_chat_parent_id=allowed_root,
        labels={SIDE_CHAT_LABEL_KEY: "1"},
    )
    store.create_conversation(
        title="SideChatOverridesLabel",
        project_id=None,
        side_chat_parent_id=foreign_root,
        labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: allowed_root},
    )
    store.create_conversation(
        title="SideChatUpperPrefix",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"AGY_CONV_{allowed_root}",
        },
    )
    store.create_conversation(
        title="SideChatUnknownPrefix",
        project_id=None,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: f"unknown_{allowed_root}",
        },
    )

    page = store.list_conversations(project_ids=[allowed_project], limit=50)
    assert {conv.id for conv in page.data} == {
        allowed_root,
        side_chat_col,
        side_chat_label,
        side_chat_label_agy_conv,
        side_chat_label_agy_conv_dashed,
        side_chat_label_conv,
        nested_side_chat,
    }


def test_normalized_side_chat_source_expr_pg_compile_and_parity() -> None:
    """PostgreSQL compilation handles every legacy prefix and matches normalize_uuid."""
    import uuid

    from sqlalchemy import create_engine, literal, select
    from sqlalchemy.dialects import postgresql

    from omnigent.db.db_models import SqlConversationLabel
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        _normalized_side_chat_source_expr,
    )
    from omnigent.util.uuid import _LEGACY_ID_PREFIXES, normalize_uuid

    expr = _normalized_side_chat_source_expr(SqlConversationLabel.value)
    compiled_pg = str(
        select(expr).compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "CASE" in compiled_pg
    for prefix in _LEGACY_ID_PREFIXES:
        assert f"'{prefix}_'" in compiled_pg

    sample_hex = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret
    sample_dashed = str(uuid.UUID(sample_hex))
    samples = [
        sample_hex,
        sample_hex.upper(),
        sample_dashed,
        sample_dashed.upper(),
        f"conv_{sample_hex}",
        f"agy_conv_{sample_hex}",
        f"agy_conv_{sample_dashed.upper()}",
        f"ag_{sample_hex}",
        f"AGY_CONV_{sample_hex}",
        f"CONV_{sample_hex}",
        f"unknown_{sample_hex}",
        f"agy_conv_agy_conv_{sample_hex}",
        f"conv_{sample_hex}extra",
        f" {sample_hex}",
        "",
    ]
    engine = create_engine("sqlite:///:memory:")
    with engine.connect() as conn:
        for raw in samples:
            sql_value = conn.execute(
                select(_normalized_side_chat_source_expr(literal(raw)))
            ).scalar()
            expected_match = normalize_uuid(raw) == sample_hex
            sql_match = sql_value == sample_hex
            assert sql_match is expected_match, f"mismatch for {raw!r}: sql={sql_value!r}"


@pytest.mark.asyncio
async def test_search_history_candidate_deadline_returns_promptly(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-2 F3 / Pass-6 F4: blocked multi-session lookup times out deterministically."""
    import asyncio
    import contextlib
    import threading

    from omnigent.server.routes.sessions import routes_items

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    _seed_session(db_uri, agent_id, ALICE, title="Delayed Lookup Session")
    orig_list = SqlAlchemyConversationStore.list_conversations
    loop = asyncio.get_running_loop()
    started = threading.Event()
    started_async = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    seen_timeouts: list[float | None] = []
    pending_tasks: list[asyncio.Task[object]] = []

    def _blocked_list(
        self: SqlAlchemyConversationStore, *args: object, **kwargs: object
    ) -> object:
        started.set()
        loop.call_soon_threadsafe(started_async.set)
        release.wait(timeout=5.0)
        try:
            return orig_list(self, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            finished.set()

    async def _timeout_once_started(awaitable: object, timeout: float | None = None) -> object:
        seen_timeouts.append(timeout)
        task = asyncio.create_task(awaitable)  # type: ignore[arg-type]
        pending_tasks.append(task)
        await started_async.wait()
        task.cancel()
        raise TimeoutError

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations", _blocked_list)
    monkeypatch.setattr(routes_items.asyncio, "wait_for", _timeout_once_started)
    try:
        resp = await multi_user_client.get(
            "/v1/sessions/search-history",
            params={"query": "anything", "timeout_s": 5.0},
            headers=_as_user(ALICE),
        )
        assert len(seen_timeouts) == 1
        assert seen_timeouts[0] is not None and 0.0 < seen_timeouts[0] <= 5.0
        assert started.is_set()
        assert not release.is_set()
        assert not finished.is_set()
        assert resp.status_code == 200
        assert resp.json() == {"data": [], "has_more": False, "truncated": True}
    finally:
        release.set()
        for task in pending_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


@pytest.mark.asyncio
async def test_search_history_single_session_deadline_returns_promptly(
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pass-3 F3 / Pass-6 F4: blocked single-session lookup times out deterministically."""
    import asyncio
    import contextlib
    import threading

    from omnigent.server.routes.sessions import routes_items

    agent_id = (await create_test_agent(multi_user_client, user=ALICE))["id"]
    sid = _seed_session(db_uri, agent_id, ALICE, title="Single Slow Lookup Session")
    orig_require = routes_items.require_access_and_level_sync
    loop = asyncio.get_running_loop()
    started = threading.Event()
    started_async = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    seen_timeouts: list[float | None] = []
    pending_tasks: list[asyncio.Task[object]] = []

    def _blocked_require(*args: object, **kwargs: object) -> object:
        started.set()
        loop.call_soon_threadsafe(started_async.set)
        release.wait(timeout=5.0)
        try:
            return orig_require(*args, **kwargs)  # type: ignore[arg-type]
        finally:
            finished.set()

    async def _timeout_once_started(awaitable: object, timeout: float | None = None) -> object:
        seen_timeouts.append(timeout)
        task = asyncio.create_task(awaitable)  # type: ignore[arg-type]
        pending_tasks.append(task)
        await started_async.wait()
        task.cancel()
        raise TimeoutError

    monkeypatch.setattr(routes_items, "require_access_and_level_sync", _blocked_require)
    monkeypatch.setattr(routes_items.asyncio, "wait_for", _timeout_once_started)
    try:
        resp = await multi_user_client.get(
            "/v1/sessions/search-history",
            params={"conversation_id": sid, "query": "anything", "timeout_s": 5.0},
            headers=_as_user(ALICE),
        )
        assert len(seen_timeouts) == 1
        assert seen_timeouts[0] is not None and 0.0 < seen_timeouts[0] <= 5.0
        assert started.is_set()
        assert not release.is_set()
        assert not finished.is_set()
        assert resp.status_code == 200
        assert resp.json() == {"data": [], "has_more": False, "truncated": True}
    finally:
        release.set()
        for task in pending_tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
