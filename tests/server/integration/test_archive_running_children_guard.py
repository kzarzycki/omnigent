"""Integration tests for the archive safety guard against running child sessions."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from omnigent.runner.session_projects import execute_session_update
from omnigent.runner.tool_dispatch import _session_close_via_rest
from omnigent.runtime import session_stream
from omnigent.server.routes import sessions as _sessions_facade
from omnigent.server.routes._sessions import common as _sessions_common
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.builtins.session_projects import SysSessionUpdateTool
from omnigent.tools.builtins.spawn import SysSessionCloseTool
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_archive_stop_grace() -> Any:
    with patch.object(_sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
        yield


async def test_archive_refused_with_409_for_running_direct_child(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    parent = await create_test_session(client, name="parent-direct-guard")
    parent_id = parent["id"]
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        kind="sub_agent",
        title="worker:lane-1",
        parent_conversation_id=parent_id,
        agent_id=parent["agent_id"],
    )
    _sessions_common._session_status_cache[child.id] = "running"
    try:
        resp = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": True})
        assert resp.status_code == 409
        body = resp.json()
        detail = body.get("error", {}).get("message", "")
        assert child.id in detail
        assert "force=true" in detail
        # Parent remains unarchived.
        snap = (await client.get(f"/v1/sessions/{parent_id}")).json()
        assert snap["archived"] is False
    finally:
        _sessions_common._session_status_cache.pop(child.id, None)


async def test_archive_refused_with_409_for_running_created_child(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    parent = await create_test_session(client, name="parent-created-guard")
    parent_id = parent["id"]
    child = await create_test_session(client, name="created-worker")
    child_id = child["id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(child_id, {CREATED_BY_SESSION_LABEL_KEY: parent_id})
    store.set_session_live_status(child_id, "running")

    resp = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": True})
    assert resp.status_code == 409
    assert child_id in resp.json()["error"]["message"]


async def test_archive_refused_with_409_for_running_nested_descendant(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    root = await create_test_session(client, name="root-nested-guard")
    root_id = root["id"]
    store = SqlAlchemyConversationStore(db_uri)
    middle = store.create_conversation(
        kind="sub_agent",
        title="middle",
        parent_conversation_id=root_id,
        agent_id=root["agent_id"],
    )
    grandchild = store.create_conversation(
        title="grandchild",
        agent_id=root["agent_id"],
    )
    store.set_labels(grandchild.id, {CREATED_BY_SESSION_LABEL_KEY: middle.id})
    store.set_session_live_status(grandchild.id, "waiting")

    resp = await client.patch(f"/v1/sessions/{root_id}", json={"archived": True})
    assert resp.status_code == 409
    assert grandchild.id in resp.json()["error"]["message"]


async def test_archive_with_force_succeeds_and_emits_session_warning(
    client: httpx.AsyncClient,
    db_uri: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = await create_test_session(client, name="parent-force-archive")
    parent_id = parent["id"]
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        kind="sub_agent",
        title="worker:active",
        parent_conversation_id=parent_id,
        agent_id=parent["agent_id"],
    )
    _sessions_common._session_status_cache[child.id] = "running"

    received: list[dict[str, Any]] = []
    ready = asyncio.Event()

    async def _collect() -> None:
        async for evt in session_stream.subscribe(parent_id):
            received.append(evt)
            if evt.get("type") == "session.warning":
                ready.set()
                break

    sub_task = asyncio.create_task(_collect())
    await asyncio.sleep(0)
    try:
        with caplog.at_level(logging.WARNING):
            resp = await client.patch(
                f"/v1/sessions/{parent_id}",
                json={"archived": True, "force": True},
            )
        assert resp.status_code == 200
        assert resp.json()["archived"] is True

        await asyncio.wait_for(ready.wait(), timeout=2.0)
        warnings = [evt for evt in received if evt.get("type") == "session.warning"]
        assert len(warnings) == 1
        assert warnings[0]["session_id"] == parent_id
        assert warnings[0]["code"] == "archived_with_running_children"
        assert warnings[0]["details"] == {
            "running_child_ids": [child.id],
            "running_children_count": 1,
        }
        assert any("force-archived" in rec.message for rec in caplog.records)
    finally:
        sub_task.cancel()
        session_stream.close(parent_id)
        _sessions_common._session_status_cache.pop(child.id, None)


async def test_archive_without_force_succeeds_once_children_idle_archived_or_closed(
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    parent = await create_test_session(client, name="parent-settled-children")
    parent_id = parent["id"]
    store = SqlAlchemyConversationStore(db_uri)

    idle_child = store.create_conversation(
        kind="sub_agent",
        title="idle-child",
        parent_conversation_id=parent_id,
        agent_id=parent["agent_id"],
    )
    store.set_session_live_status(idle_child.id, "idle")

    archived_child = store.create_conversation(
        kind="sub_agent",
        title="archived-child",
        parent_conversation_id=parent_id,
        agent_id=parent["agent_id"],
    )
    store.set_session_live_status(archived_child.id, "running")
    store.update_conversation(archived_child.id, archived=True)

    closed_child = store.create_conversation(
        title="closed-child",
        agent_id=parent["agent_id"],
    )
    store.set_labels(
        closed_child.id,
        {
            CREATED_BY_SESSION_LABEL_KEY: parent_id,
            CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE,
        },
    )
    store.set_session_live_status(closed_child.id, "running")

    resp = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": True})
    assert resp.status_code == 200
    assert resp.json()["archived"] is True


async def test_tool_schemas_expose_force_boolean() -> None:
    close_props = SysSessionCloseTool().get_schema()["function"]["parameters"]["properties"]
    assert close_props["force"]["type"] == "boolean"

    update_props = SysSessionUpdateTool().get_schema()["function"]["parameters"]["properties"]
    assert update_props["force"]["type"] == "boolean"


async def test_sys_session_close_rest_forwards_force_flag() -> None:
    caller_id = "1" * 32
    target_id = "2" * 32
    patch_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/v1/sessions/{target_id}":
            return httpx.Response(
                200,
                json={
                    "id": target_id,
                    "root_conversation_id": caller_id,
                    "parent_session_id": caller_id,
                    "title": "worker:lane",
                    "agent_name": "worker",
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{caller_id}":
            return httpx.Response(
                200,
                json={"id": caller_id, "root_conversation_id": caller_id},
            )
        if request.method == "PATCH" and request.url.path == f"/v1/sessions/{target_id}":
            patch_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": target_id, "archived": True})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://example.invalid"
    ) as mock_client:
        res_default = json.loads(
            await _session_close_via_rest({"conversation_id": target_id}, caller_id, mock_client)
        )
        assert res_default["closed"] is True
        assert "force" not in patch_bodies[-1]

        res_forced = json.loads(
            await _session_close_via_rest(
                {"conversation_id": target_id, "force": True}, caller_id, mock_client
            )
        )
        assert res_forced["closed"] is True
        assert patch_bodies[-1]["force"] is True

        res_invalid = json.loads(
            await _session_close_via_rest(
                {"conversation_id": target_id, "force": "yes"}, caller_id, mock_client
            )
        )
        assert "error" in res_invalid


async def test_sys_session_update_forwards_force_flag() -> None:
    source_id = "3" * 32
    target_id = "4" * 32
    patch_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/info":
            return httpx.Response(
                200,
                json={
                    "session_organize_source_checks": True,
                    "session_archive_runner_checks": True,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{target_id}":
            return httpx.Response(
                200,
                json={"id": target_id, "archived": False, "labels": {}},
            )
        if request.method == "PATCH" and request.url.path == f"/v1/sessions/{target_id}":
            patch_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": target_id, "archived": True})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://example.invalid"
    ) as mock_client:
        res = json.loads(
            await execute_session_update(
                {"session_id": target_id, "archived": True, "force": True},
                mock_client,
                source_id,
            )
        )
        assert res["status"] == "updated"
        assert patch_bodies[-1] == {"archived": True, "force": True}

        bad = json.loads(
            await execute_session_update(
                {"session_id": target_id, "archived": True, "force": "true"},
                mock_client,
                source_id,
            )
        )
        assert "force must be true or false" in bad["error"]


async def test_archive_refused_for_waiting_child_and_direct_waiting_status(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server import session_orchestration

    parent = await create_test_session(client, name="parent-waiting-guard")
    parent_id = parent["id"]
    store = SqlAlchemyConversationStore(db_uri)
    child = store.create_conversation(
        kind="sub_agent",
        title="worker:waiting",
        parent_conversation_id=parent_id,
        agent_id=parent["agent_id"],
    )
    store.set_session_live_status(child.id, "waiting")

    resp = await client.patch(f"/v1/sessions/{parent_id}", json={"archived": True})
    assert resp.status_code == 409
    assert child.id in resp.json().get("error", {}).get("message", "")

    # Also verify find_running_child_sessions treats a direct "waiting" status as active.
    from omnigent.server.routes._sessions import helpers as _sessions_helpers

    monkeypatch.setattr(
        _sessions_helpers,
        "_session_status_from_cache",
        lambda cid, _live: "waiting" if cid == child.id else "idle",
    )
    found = session_orchestration.find_running_child_sessions(parent_id, store)
    assert [conv.id for conv in found] == [child.id]


async def test_sys_session_update_forwards_force_flag_for_sub_agent() -> None:
    source_id = "5" * 32
    parent_id = "6" * 32
    sub_agent_id = "7" * 32
    patch_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/info":
            return httpx.Response(
                200,
                json={
                    "session_organize_source_checks": True,
                    "session_archive_runner_checks": True,
                },
            )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{sub_agent_id}":
            # Already-archived unclosed sub-agent: _session_changes omits archived/force,
            # so the post-_close_sub_agent branch must forward force=True onto the PATCH.
            return httpx.Response(
                200,
                json={
                    "id": sub_agent_id,
                    "archived": True,
                    "labels": {},
                    "parent_session_id": parent_id,
                },
            )
        if request.method == "PATCH" and request.url.path == f"/v1/sessions/{sub_agent_id}":
            patch_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": sub_agent_id, "archived": True})
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://example.invalid"
    ) as mock_client:
        res = json.loads(
            await execute_session_update(
                {"session_id": sub_agent_id, "archived": True, "force": True},
                mock_client,
                source_id,
            )
        )
        assert res["status"] == "updated"
        assert patch_bodies[-1]["archived"] is True
        assert patch_bodies[-1]["force"] is True
        assert patch_bodies[-1]["labels"] == {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE}
