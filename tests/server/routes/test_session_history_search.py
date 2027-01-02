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
    readers: tuple[str, ...] = (),
) -> str:
    store = SqlAlchemyConversationStore(db_uri)
    perms = SqlAlchemyPermissionStore(db_uri)
    conv = store.create_conversation(agent_id=agent_id, title=title, project_id=project_id)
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
