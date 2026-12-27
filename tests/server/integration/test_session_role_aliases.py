"""Integration tests for session role aliases, atomic rebind, and superseded auto-forwarding."""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server import idle_queue, session_subscriptions
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.routes import sessions as sessions_facade
from omnigent.stores.conversation_store import (
    MAX_SUPERSEDED_REDIRECT_HOPS,
    SupersessionCycleError,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_session
from tests.server.integration.test_managed_startup_inputs import auth_app as auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)

pytestmark = pytest.mark.asyncio

_RUNNER_TOKEN = "role-alias-test-runner-token"
_ALICE_HEADERS = {"X-Forwarded-Email": "alice@example.com"}


class _RecordingRunner:
    """In-memory runner transport that records delivered messages per session."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")
        if request.method != "POST" or len(parts) < 4 or not request.content:
            return httpx.Response(200, json={})
        session_id = parts[3]
        self.events.append((session_id, json.loads(request.content)))
        return httpx.Response(200, json={"queued": False})

    def messages_for(self, session_id: str) -> list[str]:
        return [
            body["content"][0]["text"]
            for sid, body in self.events
            if sid == session_id and body.get("type") == "message"
        ]


@pytest.fixture
async def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_RecordingRunner]:
    fake = _RecordingRunner()

    async def get_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return fake.client

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_relay_ready", AsyncMock())
    async with fake.client:
        yield fake


async def _bind_session(client: httpx.AsyncClient, db_uri: str, name: str) -> str:
    session_id = (
        await create_test_session(
            client,
            name=name,
            executor={"type": "omnigent", "config": {"harness": "claude-native"}},
        )
    )["id"]
    store = SqlAlchemyConversationStore(db_uri)
    assert store.set_runner_id(session_id, token_bound_runner_id(_RUNNER_TOKEN))
    return session_id


async def _send_peer_message(
    client: httpx.AsyncClient,
    source_id: str,
    target: str,
    message: str,
) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{target}/events",
        headers={
            ORCHESTRATION_SOURCE_HEADER: source_id,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        },
        json={"type": "session_message", "data": {"message": message}},
    )


async def test_role_alias_rest_crud_and_pagination(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    s1 = await _bind_session(auth_client, db_uri, "coord-1")
    s2 = await _bind_session(auth_client, db_uri, "pm-1")

    # Invalid format -> 400
    bad = await auth_client.put("/v1/session-aliases/not-a-role", json={"session_id": s1})
    assert bad.status_code == 400

    # Unbound resolve -> 404
    missing = await auth_client.get("/v1/session-aliases/role:coordinator")
    assert missing.status_code == 404

    # Bind two aliases
    r1 = await auth_client.put("/v1/session-aliases/role:coordinator", json={"session_id": s1})
    assert r1.status_code == 200, r1.text
    assert r1.json()["alias"] == "role:coordinator"
    assert r1.json()["session_id"] == s1
    assert r1.json()["previous_session_id"] is None

    r2 = await auth_client.put("/v1/session-aliases/role:project-a-pm", json={"session_id": s2})
    assert r2.status_code == 200, r2.text

    # Resolve
    resolved = await auth_client.get("/v1/session-aliases/role:coordinator")
    assert resolved.status_code == 200
    assert resolved.json()["session_id"] == s1

    # Paginated list
    page1 = await auth_client.get("/v1/session-aliases", params={"limit": 1})
    assert page1.status_code == 200
    body1 = page1.json()
    assert len(body1["data"]) == 1
    assert body1["data"][0]["alias"] == "role:coordinator"
    assert body1["has_more"] is True
    assert body1["last_id"] == "role:coordinator"

    page2 = await auth_client.get(
        "/v1/session-aliases", params={"limit": 1, "after": body1["last_id"]}
    )
    assert page2.status_code == 200
    body2 = page2.json()
    assert [row["alias"] for row in body2["data"]] == ["role:project-a-pm"]
    assert body2["has_more"] is False

    # Unbind is idempotent
    d1 = await auth_client.delete("/v1/session-aliases/role:coordinator")
    assert d1.status_code == 204
    d2 = await auth_client.delete("/v1/session-aliases/role:coordinator")
    assert d2.status_code == 204
    assert (await auth_client.get("/v1/session-aliases/role:coordinator")).status_code == 404


async def test_session_message_routes_via_role_alias_and_superseded_auto_forward(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "worker-sender")
    coord_old = await _bind_session(auth_client, db_uri, "coord-old")
    coord_new = await _bind_session(auth_client, db_uri, "coord-new")

    bind = await auth_client.put(
        "/v1/session-aliases/role:coordinator", json={"session_id": coord_old}
    )
    assert bind.status_code == 200

    # 1. Message addressed to role:coordinator delivers to coord_old
    m1 = await _send_peer_message(auth_client, sender, "role:coordinator", "hello old coordinator")
    assert m1.status_code == 202, m1.text
    assert m1.json()["resolved_session_id"] == coord_old
    assert any("hello old coordinator" in msg for msg in runner.messages_for(coord_old))

    # 2. Atomic rebind to coord_new
    rebind = await auth_client.post(
        "/v1/session-aliases/role:coordinator/rebind",
        json={"new_session_id": coord_new},
    )
    assert rebind.status_code == 200, rebind.text
    rebind_body = rebind.json()
    assert rebind_body["old_session_id"] == coord_old
    assert rebind_body["new_session_id"] == coord_new
    assert rebind_body["superseded"] is True

    # 3. Message addressed to role:coordinator now delivers to coord_new
    m2 = await _send_peer_message(auth_client, sender, "role:coordinator", "hello new coordinator")
    assert m2.status_code == 202, m2.text
    assert m2.json()["resolved_session_id"] == coord_new
    assert any("hello new coordinator" in msg for msg in runner.messages_for(coord_new))

    # 4. Late in-flight message addressed to old raw session_id auto-forwards with redirect header
    m3 = await _send_peer_message(auth_client, sender, coord_old, "late in-flight ping")
    assert m3.status_code == 202, m3.text
    assert m3.json()["resolved_session_id"] == coord_new
    assert m3.json()["redirected_from"] == coord_old
    forwarded_msgs = runner.messages_for(coord_new)
    assert any(
        f"[Message from session {sender}]\n"
        f"[redirected from superseded session {coord_old}]\n"
        "late in-flight ping" in msg
        for msg in forwarded_msgs
    ), forwarded_msgs


async def test_atomic_rebind_transfers_and_deduplicates_subscriptions(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    coord_old = await _bind_session(auth_client, db_uri, "coord-old")
    coord_new = await _bind_session(auth_client, db_uri, "coord-new")
    worker_a = await _bind_session(auth_client, db_uri, "worker-a")
    worker_b = await _bind_session(auth_client, db_uri, "worker-b")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:coordinator", json={"session_id": coord_old}
        )
    ).status_code == 200

    # coord_old watches worker_a (quiet_seconds=120), worker_b, and coord_new (self-skip)
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions",
            json={"session_id": worker_a, "quiet_seconds": 120},
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions",
            json={"session_id": worker_b},
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions",
            json={"session_id": coord_new},
        )
    ).status_code == 200

    # coord_new already watches worker_b (should deduplicate)
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_new}/subscriptions",
            json={"session_id": worker_b},
        )
    ).status_code == 200

    rebind = await auth_client.post(
        "/v1/session-aliases/role:coordinator/rebind",
        json={"new_session_id": coord_new},
    )
    assert rebind.status_code == 200, rebind.text
    body = rebind.json()
    assert body["transferred_subscriptions"] == [worker_a]
    assert body["deduplicated_subscriptions"] == [worker_b]
    assert body["skipped_self_subscriptions"] == [coord_new]

    # Verify old session has zero subscriptions left and new session holds worker_a + worker_b
    old_subs = (await auth_client.get(f"/v1/sessions/{coord_old}/subscriptions")).json()["data"]
    assert old_subs == []
    new_subs_resp = await auth_client.get(f"/v1/sessions/{coord_new}/subscriptions")
    new_subs = {
        row["session_id"]: row.get("quiet_seconds") for row in new_subs_resp.json()["data"]
    }
    assert new_subs == {worker_a: 120, worker_b: None}

    # Turn end on worker_b wakes coord_new, not coord_old
    ev = await auth_client.post(
        f"/v1/sessions/{worker_b}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "idle", "turn_completed": True, "response_id": "wake-rebind-1"},
        },
    )
    assert ev.status_code == 202
    for _ in range(5):
        await asyncio.sleep(0)
        await asyncio.gather(*list(session_subscriptions._tasks), return_exceptions=True)
    await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)
    assert runner.messages_for(coord_old) == []
    assert any(worker_b in msg for msg in runner.messages_for(coord_new))


async def test_multi_hop_chain_cycle_protection_and_dead_end(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "sender")
    s1 = await _bind_session(auth_client, db_uri, "hop-1")
    s2 = await _bind_session(auth_client, db_uri, "hop-2")
    s3 = await _bind_session(auth_client, db_uri, "hop-3")

    assert (
        await auth_client.put("/v1/session-aliases/role:lead", json={"session_id": s1})
    ).status_code == 200
    assert (
        await auth_client.post("/v1/session-aliases/role:lead/rebind", json={"new_session_id": s2})
    ).status_code == 200
    assert (
        await auth_client.post("/v1/session-aliases/role:lead/rebind", json={"new_session_id": s3})
    ).status_code == 200

    # Multi-hop A -> B -> C delivers to C with redirected header naming A
    resp = await _send_peer_message(auth_client, sender, s1, "multi-hop message")
    assert resp.status_code == 202, resp.text
    assert resp.json()["resolved_session_id"] == s3
    assert resp.json()["redirected_from"] == s1
    assert any(
        f"[redirected from superseded session {s1}]\nmulti-hop message" in msg
        for msg in runner.messages_for(s3)
    )

    # Rebinding back to s1 would form a cycle (s3 -> s1 -> s2 -> s3) -> 409 Conflict
    cycle_rebind = await auth_client.post(
        "/v1/session-aliases/role:lead/rebind", json={"new_session_id": s1}
    )
    assert cycle_rebind.status_code == 409

    # Explicit cycle in store -> 409 Conflict on message send
    store = SqlAlchemyConversationStore(db_uri)
    c1 = await _bind_session(auth_client, db_uri, "cycle-1")
    c2 = await _bind_session(auth_client, db_uri, "cycle-2")
    store.set_session_supersession(c1, c2)
    store.set_session_supersession(c2, c1)
    with pytest.raises(SupersessionCycleError) as exc_info:
        store.resolve_superseded_session(c1)
    assert exc_info.value.bounded is False
    cycle_send = await _send_peer_message(auth_client, sender, c1, "looping message")
    assert cycle_send.status_code == 409

    # Exceeding max hop depth -> 409 Conflict
    chain_ids = [
        await _bind_session(auth_client, db_uri, f"chain-{idx}")
        for idx in range(MAX_SUPERSEDED_REDIRECT_HOPS + 2)
    ]
    for src, dst in itertools.pairwise(chain_ids):
        store.set_session_supersession(src, dst)
    with pytest.raises(SupersessionCycleError) as bounded_exc:
        store.resolve_superseded_session(chain_ids[0])
    assert bounded_exc.value.bounded is True
    long_send = await _send_peer_message(auth_client, sender, chain_ids[0], "too many hops")
    assert long_send.status_code == 409

    # Dead end (superseded target deleted) -> 404 Not Found
    d1 = await _bind_session(auth_client, db_uri, "dead-1")
    d2 = await _bind_session(auth_client, db_uri, "dead-2")
    store.set_session_supersession(d1, d2)
    await store.delete_conversation(d2)
    dead_send = await _send_peer_message(auth_client, sender, d1, "to deleted target")
    assert dead_send.status_code == 404


async def test_mcp_tools_execute_bind_resolve_list_rebind_unbind(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    s1 = await _bind_session(auth_client, db_uri, "mcp-1")
    s2 = await _bind_session(auth_client, db_uri, "mcp-2")

    bound = json.loads(
        await execute_tool(
            tool_name="sys_session_alias_bind",
            arguments=json.dumps({"alias": "role:project-b-pm", "session_id": s1}),
            conversation_id=s1,
            server_client=auth_client,
        )
    )
    assert bound["alias"] == "role:project-b-pm"
    assert bound["session_id"] == s1

    resolved = json.loads(
        await execute_tool(
            tool_name="sys_session_alias_resolve",
            arguments=json.dumps({"alias": "role:project-b-pm"}),
            conversation_id=s1,
            server_client=auth_client,
        )
    )
    assert resolved["session_id"] == s1

    listed = json.loads(
        await execute_tool(
            tool_name="sys_session_alias_list",
            arguments="{}",
            conversation_id=s1,
            server_client=auth_client,
        )
    )
    assert [item["alias"] for item in listed["data"]] == ["role:project-b-pm"]

    rebound = json.loads(
        await execute_tool(
            tool_name="sys_session_rebind",
            arguments=json.dumps({"alias": "role:project-b-pm", "new_session_id": s2}),
            conversation_id=s1,
            server_client=auth_client,
        )
    )
    assert rebound["old_session_id"] == s1
    assert rebound["new_session_id"] == s2
    assert rebound["superseded"] is True

    unbound = json.loads(
        await execute_tool(
            tool_name="sys_session_alias_unbind",
            arguments=json.dumps({"alias": "role:project-b-pm"}),
            conversation_id=s1,
            server_client=auth_client,
        )
    )
    assert unbound == {"unbound": "role:project-b-pm"}


async def test_feature_flag_disabled_blocks_aliases_and_supersession_forwarding(
    auth_client: httpx.AsyncClient,
    auth_app: Any,
    db_uri: str,
    runner: _RecordingRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "flag-sender")
    s1 = await _bind_session(auth_client, db_uri, "flag-old")
    s2 = await _bind_session(auth_client, db_uri, "flag-new")

    # Bind & rebind while enabled
    assert (
        await auth_client.put("/v1/session-aliases/role:coordinator", json={"session_id": s1})
    ).status_code == 200
    assert (
        await auth_client.post(
            "/v1/session-aliases/role:coordinator/rebind", json={"new_session_id": s2}
        )
    ).status_code == 200

    # Disable feature flag on app
    monkeypatch.setattr(
        auth_app.state,
        "feature_flags",
        resolve_feature_flags({FEATURES_ENV_VAR: "-session_role_aliases"}),
    )

    assert (await auth_client.get("/v1/session-aliases")).status_code == 403
    assert (await auth_client.get("/v1/session-aliases/role:coordinator")).status_code == 403
    assert (
        await auth_client.put("/v1/session-aliases/role:coordinator", json={"session_id": s2})
    ).status_code == 403
    assert (
        await auth_client.post(
            "/v1/session-aliases/role:coordinator/rebind", json={"new_session_id": s2}
        )
    ).status_code == 403
    assert (await auth_client.delete("/v1/session-aliases/role:coordinator")).status_code == 403

    # Sending to role:<slug> is refused with 403
    role_send = await _send_peer_message(auth_client, sender, "role:coordinator", "blocked")
    assert role_send.status_code == 403

    # Sending to superseded raw s1 delivers directly to s1 without forwarding to s2
    raw_send = await _send_peer_message(auth_client, sender, s1, "direct while flag off")
    assert raw_send.status_code == 202, raw_send.text
    assert "redirected_from" not in raw_send.json()
    assert any("direct while flag off" in msg for msg in runner.messages_for(s1))
    assert runner.messages_for(s2) == []
