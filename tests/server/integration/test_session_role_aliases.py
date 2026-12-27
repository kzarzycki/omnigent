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
from starlette.datastructures import Headers

from omnigent.entities.conversation import SubscriptionNotice
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.server import idle_queue, session_subscriptions
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import (
    MAX_SUPERSEDED_REDIRECT_HOPS,
    SessionAliasConflictError,
    SupersessionCycleError,
)
from omnigent.stores.conversation_store import (
    sqlalchemy_store as sqlalchemy_store_mod,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_session
from tests.server.integration.test_managed_startup_inputs import auth_app as auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)

pytestmark = pytest.mark.asyncio

_RUNNER_TOKEN = "role-alias-test-runner-token"
_ALICE_HEADERS = {"X-Forwarded-Email": "alice@example.com"}
_BOB_HEADERS = {"X-Forwarded-Email": "bob@example.com"}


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


async def test_rebind_requires_owner_isolation_and_blocks_editor_hijack(
    auth_client: httpx.AsyncClient,
    startup_permissions: SqlAlchemyPermissionStore,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "alice-sender")
    coord_old = await _bind_session(auth_client, db_uri, "alice-coord")
    worker_a = await _bind_session(auth_client, db_uri, "alice-worker")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:coordinator", json={"session_id": coord_old}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions", json={"session_id": worker_a}
        )
    ).status_code == 200

    # Grant Bob edit (not owner) access on Alice's coordinator session.
    startup_permissions.grant("bob@example.com", coord_old, LEVEL_EDIT)

    # Bob creates his own private session and binds his own alias to Alice's shared session.
    auth_client.headers.update(_BOB_HEADERS)
    bob_private = await _bind_session(auth_client, db_uri, "bob-private")
    assert (
        await auth_client.put(
            "/v1/session-aliases/role:coordinator", json={"session_id": coord_old}
        )
    ).status_code == 200

    # Bob (editor, not owner) attempting to rebind to his private session must get 403.
    hijack = await auth_client.post(
        "/v1/session-aliases/role:coordinator/rebind",
        json={"new_session_id": bob_private},
    )
    assert hijack.status_code == 403, hijack.text

    # Bob also cannot hijack via first-time previous_session_id handover.
    first_time_hijack = await auth_client.post(
        "/v1/session-aliases/role:hijack/rebind",
        json={"new_session_id": bob_private, "previous_session_id": coord_old},
    )
    assert first_time_hijack.status_code == 403, first_time_hijack.text

    # Grant Alice edit (not owner) access on Bob's session: Alice cannot hand over into it either.
    startup_permissions.grant("alice@example.com", bob_private, LEVEL_EDIT)
    auth_client.headers.update(_ALICE_HEADERS)
    into_editor_target = await auth_client.post(
        "/v1/session-aliases/role:coordinator/rebind",
        json={"new_session_id": bob_private},
    )
    assert into_editor_target.status_code == 403, into_editor_target.text

    # Verify zero state mutation: no supersession, unchanged alias, unchanged subscriptions,
    # and Alice's alias and raw sends still deliver to coord_old.
    store = SqlAlchemyConversationStore(db_uri)
    assert store.get_session_supersession(coord_old) is None

    resolved = await auth_client.get("/v1/session-aliases/role:coordinator")
    assert resolved.status_code == 200
    assert resolved.json()["session_id"] == coord_old

    old_subs = (await auth_client.get(f"/v1/sessions/{coord_old}/subscriptions")).json()["data"]
    assert [row["session_id"] for row in old_subs] == [worker_a]

    auth_client.headers.update(_BOB_HEADERS)
    bob_subs = (await auth_client.get(f"/v1/sessions/{bob_private}/subscriptions")).json()["data"]
    assert bob_subs == []

    auth_client.headers.update(_ALICE_HEADERS)
    via_alias = await _send_peer_message(auth_client, sender, "role:coordinator", "alias ok")
    assert via_alias.status_code == 202, via_alias.text
    assert via_alias.json()["resolved_session_id"] == coord_old
    assert any("alias ok" in msg for msg in runner.messages_for(coord_old))

    via_raw = await _send_peer_message(auth_client, sender, coord_old, "raw ok")
    assert via_raw.status_code == 202, via_raw.text
    assert "redirected_from" not in via_raw.json()
    assert any("raw ok" in msg for msg in runner.messages_for(coord_old))


async def test_bind_and_rebind_reject_already_superseded_target(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    s1 = await _bind_session(auth_client, db_uri, "sup-a")
    s2 = await _bind_session(auth_client, db_uri, "sup-b")
    s3 = await _bind_session(auth_client, db_uri, "sup-c")
    worker = await _bind_session(auth_client, db_uri, "sup-worker")

    # Hand over s1 -> s2 so s1 is superseded.
    assert (
        await auth_client.put("/v1/session-aliases/role:primary", json={"session_id": s1})
    ).status_code == 200
    assert (
        await auth_client.post(
            "/v1/session-aliases/role:primary/rebind", json={"new_session_id": s2}
        )
    ).status_code == 200

    # Binding another role to superseded s1 -> 409 Conflict, alias remains unbound.
    bad_bind = await auth_client.put("/v1/session-aliases/role:secondary", json={"session_id": s1})
    assert bad_bind.status_code == 409, bad_bind.text
    assert "superseded" in bad_bind.text.lower()
    assert (await auth_client.get("/v1/session-aliases/role:secondary")).status_code == 404

    # Rebinding an active role onto superseded s1 -> 409 Conflict, binding and subs unchanged.
    assert (
        await auth_client.put("/v1/session-aliases/role:secondary", json={"session_id": s3})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{s3}/subscriptions", json={"session_id": worker})
    ).status_code == 200

    bad_rebind = await auth_client.post(
        "/v1/session-aliases/role:secondary/rebind", json={"new_session_id": s1}
    )
    assert bad_rebind.status_code == 409, bad_rebind.text
    assert "superseded" in bad_rebind.text.lower()

    resolved = await auth_client.get("/v1/session-aliases/role:secondary")
    assert resolved.status_code == 200
    assert resolved.json()["session_id"] == s3
    store = SqlAlchemyConversationStore(db_uri)
    assert store.get_session_supersession(s3) is None
    s3_subs = (await auth_client.get(f"/v1/sessions/{s3}/subscriptions")).json()["data"]
    assert [row["session_id"] for row in s3_subs] == [worker]

    # First-time rebind using an already-superseded previous_session_id -> 409 Conflict.
    bad_prev = await auth_client.post(
        "/v1/session-aliases/role:tertiary/rebind",
        json={"new_session_id": s3, "previous_session_id": s1},
    )
    assert bad_prev.status_code == 409, bad_prev.text
    assert (await auth_client.get("/v1/session-aliases/role:tertiary")).status_code == 404


async def test_rebind_retry_replays_pending_prompts_after_transient_failure(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    runner: _RecordingRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    coord_old = await _bind_session(auth_client, db_uri, "retry-old")
    coord_new = await _bind_session(auth_client, db_uri, "retry-new")
    worker = await _bind_session(auth_client, db_uri, "retry-worker")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:coordinator", json={"session_id": coord_old}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions", json={"session_id": worker}
        )
    ).status_code == 200

    elicitation_id = "elicit-rebind-retry-1"
    pending_elicitations.record_publish(
        worker,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {"message": "Approve deployment?"},
        },
    )
    try:
        real_record = session_subscriptions.record_pending_prompts
        calls: list[tuple[str, str]] = []

        async def flaky_record(subscriber_id: str, target_id: str) -> None:
            calls.append((subscriber_id, target_id))
            if len(calls) == 1:
                raise RuntimeError("transient prompt replay failure")
            await real_record(subscriber_id, target_id)

        monkeypatch.setattr(session_subscriptions, "record_pending_prompts", flaky_record)

        # First call commits the handover in DB, then fails transiently during prompt replay.
        with pytest.raises(RuntimeError, match="transient prompt replay failure"):
            await auth_client.post(
                "/v1/session-aliases/role:coordinator/rebind",
                json={"new_session_id": coord_new},
            )
        assert calls == [(coord_new, worker)]
        assert runner.messages_for(coord_new) == []

        # Retrying the same rebind hits the same-holder path and completes prompt replay.
        retry = await auth_client.post(
            "/v1/session-aliases/role:coordinator/rebind",
            json={"new_session_id": coord_new},
        )
        assert retry.status_code == 200, retry.text
        assert calls == [(coord_new, worker), (coord_new, worker)]

        for _ in range(5):
            await asyncio.sleep(0)
            await asyncio.gather(*list(session_subscriptions._tasks), return_exceptions=True)
        await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)
        assert any(worker in msg for msg in runner.messages_for(coord_new)), runner.messages_for(
            coord_new
        )
    finally:
        pending_elicitations.resolve(worker, elicitation_id)


async def test_first_time_rebind_with_previous_session_id(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "first-sender")
    coord_old = await _bind_session(auth_client, db_uri, "first-old")
    coord_new = await _bind_session(auth_client, db_uri, "first-new")
    coord_next = await _bind_session(auth_client, db_uri, "first-next")
    worker = await _bind_session(auth_client, db_uri, "first-worker")

    # Subscribe coord_old -> worker without binding role:first-handover beforehand.
    assert (
        await auth_client.post(
            f"/v1/sessions/{coord_old}/subscriptions", json={"session_id": worker}
        )
    ).status_code == 200

    rebind = await auth_client.post(
        "/v1/session-aliases/role:first-handover/rebind",
        json={"new_session_id": coord_new, "previous_session_id": coord_old},
    )
    assert rebind.status_code == 200, rebind.text
    body = rebind.json()
    assert body["old_session_id"] == coord_old
    assert body["new_session_id"] == coord_new
    assert body["superseded"] is True
    assert body["transferred_subscriptions"] == [worker]

    # Alias resolves to coord_new with previous_session_id == coord_old.
    resolved = await auth_client.get("/v1/session-aliases/role:first-handover")
    assert resolved.status_code == 200
    assert resolved.json()["session_id"] == coord_new
    assert resolved.json()["previous_session_id"] == coord_old

    # Subscriptions moved from coord_old to coord_new.
    assert (await auth_client.get(f"/v1/sessions/{coord_old}/subscriptions")).json()["data"] == []
    new_subs = (await auth_client.get(f"/v1/sessions/{coord_new}/subscriptions")).json()["data"]
    assert [row["session_id"] for row in new_subs] == [worker]

    # Late raw message to coord_old auto-forwards to coord_new.
    forwarded = await _send_peer_message(auth_client, sender, coord_old, "first-time redirect")
    assert forwarded.status_code == 202, forwarded.text
    assert forwarded.json()["resolved_session_id"] == coord_new
    assert forwarded.json()["redirected_from"] == coord_old
    assert any("first-time redirect" in msg for msg in runner.messages_for(coord_new))

    # Mismatched previous_session_id on an already-bound alias -> 409 Conflict.
    mismatch = await auth_client.post(
        "/v1/session-aliases/role:first-handover/rebind",
        json={"new_session_id": coord_next, "previous_session_id": worker},
    )
    assert mismatch.status_code == 409, mismatch.text


async def test_rebind_enforces_subscription_cycle_and_limit_guards(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    store = SqlAlchemyConversationStore(db_uri)

    # 1. Cycle guard: coord_old -> bridge and bridge -> coord_new; transferring would form a loop.
    cycle_old = await _bind_session(auth_client, db_uri, "cycle-old")
    cycle_new = await _bind_session(auth_client, db_uri, "cycle-new")
    bridge = await _bind_session(auth_client, db_uri, "cycle-bridge")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:cycle-guard", json={"session_id": cycle_old}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{cycle_old}/subscriptions", json={"session_id": bridge}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{bridge}/subscriptions", json={"session_id": cycle_new}
        )
    ).status_code == 200

    cycle_resp = await auth_client.post(
        "/v1/session-aliases/role:cycle-guard/rebind",
        json={"new_session_id": cycle_new},
    )
    assert cycle_resp.status_code == 409, cycle_resp.text
    assert (await auth_client.get("/v1/session-aliases/role:cycle-guard")).json()[
        "session_id"
    ] == cycle_old
    assert [
        row["session_id"]
        for row in (await auth_client.get(f"/v1/sessions/{cycle_old}/subscriptions")).json()[
            "data"
        ]
    ] == [bridge]
    assert (await auth_client.get(f"/v1/sessions/{cycle_new}/subscriptions")).json()["data"] == []
    assert store.get_session_supersession(cycle_old) is None

    # 2. Limit guard: transferring would exceed MAX_SUBSCRIPTIONS_PER_SESSION on limit_new.
    monkeypatch.setattr(sqlalchemy_store_mod, "MAX_SUBSCRIPTIONS_PER_SESSION", 2)
    limit_old = await _bind_session(auth_client, db_uri, "limit-old")
    limit_new = await _bind_session(auth_client, db_uri, "limit-new")
    w1 = await _bind_session(auth_client, db_uri, "limit-w1")
    w2 = await _bind_session(auth_client, db_uri, "limit-w2")
    w3 = await _bind_session(auth_client, db_uri, "limit-w3")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:limit-guard", json={"session_id": limit_old}
        )
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{limit_old}/subscriptions", json={"session_id": w1})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{limit_old}/subscriptions", json={"session_id": w2})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{limit_new}/subscriptions", json={"session_id": w3})
    ).status_code == 200

    limit_resp = await auth_client.post(
        "/v1/session-aliases/role:limit-guard/rebind",
        json={"new_session_id": limit_new},
    )
    assert limit_resp.status_code == 409, limit_resp.text
    assert (await auth_client.get("/v1/session-aliases/role:limit-guard")).json()[
        "session_id"
    ] == limit_old
    assert sorted(
        row["session_id"]
        for row in (await auth_client.get(f"/v1/sessions/{limit_old}/subscriptions")).json()[
            "data"
        ]
    ) == sorted([w1, w2])
    assert [
        row["session_id"]
        for row in (await auth_client.get(f"/v1/sessions/{limit_new}/subscriptions")).json()[
            "data"
        ]
    ] == [w3]
    assert store.get_session_supersession(limit_old) is None


async def test_rebind_rejects_concurrent_bind_or_subscription_change_with_conflict(
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    store = SqlAlchemyConversationStore(db_uri)
    s_a = await _bind_session(auth_client, db_uri, "toctou-a")
    s_b = await _bind_session(auth_client, db_uri, "toctou-b")
    s_c = await _bind_session(auth_client, db_uri, "toctou-c")
    worker_a = await _bind_session(auth_client, db_uri, "toctou-worker-a")
    worker_b = await _bind_session(auth_client, db_uri, "toctou-worker-b")
    worker_c = await _bind_session(auth_client, db_uri, "toctou-worker-c")

    assert (
        await auth_client.put("/v1/session-aliases/role:toctou", json={"session_id": s_a})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{s_a}/subscriptions", json={"session_id": worker_a})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{s_c}/subscriptions", json={"session_id": worker_c})
    ).status_code == 200

    # Simulate a concurrent PUT bind A -> C between route validation and store commit.
    real_rebind = SqlAlchemyConversationStore.rebind_session_role_alias
    raced = False

    def racing_rebind(
        self: SqlAlchemyConversationStore,
        owner_id: str,
        alias: str,
        new_session_id: str,
        **kwargs: Any,
    ) -> Any:
        nonlocal raced
        if not raced and alias == "role:toctou":
            raced = True
            self.bind_session_role_alias(owner_id, alias, s_c)
        return real_rebind(self, owner_id, alias, new_session_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "rebind_session_role_alias", racing_rebind)

    resp = await auth_client.post(
        "/v1/session-aliases/role:toctou/rebind",
        json={"new_session_id": s_b},
    )
    assert resp.status_code == 409, resp.text
    assert raced is True

    # C must remain the active holder, unsuperseded, with its subscriptions untouched.
    resolved = await auth_client.get("/v1/session-aliases/role:toctou")
    assert resolved.status_code == 200
    assert resolved.json()["session_id"] == s_c
    assert store.get_session_supersession(s_c) is None
    assert store.get_session_supersession(s_a) is None
    assert [
        row["session_id"]
        for row in (await auth_client.get(f"/v1/sessions/{s_c}/subscriptions")).json()["data"]
    ] == [worker_c]
    assert (await auth_client.get(f"/v1/sessions/{s_b}/subscriptions")).json()["data"] == []

    # Direct store snapshot checks: stale expected_previous_session_id (unbound None) -> conflict.
    monkeypatch.setattr(SqlAlchemyConversationStore, "rebind_session_role_alias", real_rebind)
    with pytest.raises(SessionAliasConflictError):
        store.rebind_session_role_alias(
            "alice@example.com",
            "role:toctou",
            s_b,
            previous_session_id=s_a,
            expected_previous_session_id=None,
            expected_target_ids={worker_a},
        )
    assert store.get_session_supersession(s_c) is None

    # Stale expected_target_ids when a subscription is added concurrently -> conflict.
    assert (
        await auth_client.put("/v1/session-aliases/role:toctou-subs", json={"session_id": s_a})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{s_a}/subscriptions", json={"session_id": worker_b})
    ).status_code == 200
    with pytest.raises(SessionAliasConflictError):
        store.rebind_session_role_alias(
            "alice@example.com",
            "role:toctou-subs",
            s_b,
            expected_previous_session_id=s_a,
            expected_target_ids={worker_a},
        )
    assert store.get_session_supersession(s_a) is None
    assert (await auth_client.get("/v1/session-aliases/role:toctou-subs")).json()[
        "session_id"
    ] == s_a
    assert sorted(
        row["session_id"]
        for row in (await auth_client.get(f"/v1/sessions/{s_a}/subscriptions")).json()["data"]
    ) == sorted([worker_a, worker_b])


async def test_same_holder_rebind_after_put_preserves_previous_subscriber_queued_notices(
    auth_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    auth_client.headers.update(_ALICE_HEADERS)
    store = SqlAlchemyConversationStore(db_uri)
    s_a = await _bind_session(auth_client, db_uri, "put-notice-a")
    s_b = await _bind_session(auth_client, db_uri, "put-notice-b")
    worker = await _bind_session(auth_client, db_uri, "put-notice-worker")

    # Bind role to A via PUT, then re-point role to B via PUT (no supersession).
    assert (
        await auth_client.put("/v1/session-aliases/role:put-retry", json={"session_id": s_a})
    ).status_code == 200
    assert (
        await auth_client.put("/v1/session-aliases/role:put-retry", json={"session_id": s_b})
    ).status_code == 200

    # Both A and B subscribe to the same worker.
    assert (
        await auth_client.post(f"/v1/sessions/{s_a}/subscriptions", json={"session_id": worker})
    ).status_code == 200
    assert (
        await auth_client.post(f"/v1/sessions/{s_b}/subscriptions", json={"session_id": worker})
    ).status_code == 200

    # Queue a completion notice for live subscriber A.
    notice_event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "worker finished"}]},
    )
    await idle_queue.enqueue(
        store,
        s_a,
        notice_event,
        user_id="alice@example.com",
        headers=Headers({}),
        notice=SubscriptionNotice(target_id=worker, turn_outcome="completed"),
    )
    queued_before, _ = await idle_queue.snapshot(store, s_a)
    assert len(queued_before) == 1

    # Same-holder POST /rebind to B must succeed without superseding A or dropping A's notice.
    rebind = await auth_client.post(
        "/v1/session-aliases/role:put-retry/rebind",
        json={"new_session_id": s_b},
    )
    assert rebind.status_code == 200, rebind.text
    assert rebind.json()["superseded"] is False
    assert store.get_session_supersession(s_a) is None

    queued_after, _ = await idle_queue.snapshot(store, s_a)
    assert len(queued_after) == 1


async def test_rebind_rejects_revoked_target_read_access_for_bound_and_first_handover(
    auth_client: httpx.AsyncClient,
    startup_permissions: SqlAlchemyPermissionStore,
    db_uri: str,
    runner: _RecordingRunner,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)

    # Bob owns two worker sessions and temporarily grants Alice read access.
    auth_client.headers.update(_BOB_HEADERS)
    bob_worker_bound = await _bind_session(auth_client, db_uri, "bob-revoked-bound")
    bob_worker_first = await _bind_session(auth_client, db_uri, "bob-revoked-first")
    startup_permissions.grant("alice@example.com", bob_worker_bound, LEVEL_READ)
    startup_permissions.grant("alice@example.com", bob_worker_first, LEVEL_READ)

    # Alice subscribes her sessions to Bob's workers before access is revoked.
    auth_client.headers.update(_ALICE_HEADERS)
    sender = await _bind_session(auth_client, db_uri, "revoked-sender")
    bound_old = await _bind_session(auth_client, db_uri, "revoked-bound-old")
    bound_new = await _bind_session(auth_client, db_uri, "revoked-bound-new")
    first_old = await _bind_session(auth_client, db_uri, "revoked-first-old")
    first_new = await _bind_session(auth_client, db_uri, "revoked-first-new")

    assert (
        await auth_client.put(
            "/v1/session-aliases/role:revoked-bound", json={"session_id": bound_old}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{bound_old}/subscriptions", json={"session_id": bob_worker_bound}
        )
    ).status_code == 200
    assert (
        await auth_client.post(
            f"/v1/sessions/{first_old}/subscriptions", json={"session_id": bob_worker_first}
        )
    ).status_code == 200

    # Revoke Alice's read access on both targets.
    assert startup_permissions.revoke("alice@example.com", bob_worker_bound)
    assert startup_permissions.revoke("alice@example.com", bob_worker_first)

    # 1. Bound handover must fail with 403/404 and leave alias, subs, and forwarding unchanged.
    bound_resp = await auth_client.post(
        "/v1/session-aliases/role:revoked-bound/rebind",
        json={"new_session_id": bound_new},
    )
    assert bound_resp.status_code in {403, 404}, bound_resp.text
    assert (await auth_client.get("/v1/session-aliases/role:revoked-bound")).json()[
        "session_id"
    ] == bound_old
    assert store.list_session_subscriptions(bound_old) == [bob_worker_bound]
    assert store.list_session_subscriptions(bound_new) == []
    assert store.get_session_supersession(bound_old) is None

    bound_msg = await _send_peer_message(auth_client, sender, bound_old, "still bound old")
    assert bound_msg.status_code == 202, bound_msg.text
    assert "redirected_from" not in bound_msg.json()
    assert any("still bound old" in msg for msg in runner.messages_for(bound_old))
    assert runner.messages_for(bound_new) == []

    # 2. First handover (previous_session_id) must fail with 403/404 and leave state unchanged.
    first_resp = await auth_client.post(
        "/v1/session-aliases/role:revoked-first/rebind",
        json={"new_session_id": first_new, "previous_session_id": first_old},
    )
    assert first_resp.status_code in {403, 404}, first_resp.text
    assert (await auth_client.get("/v1/session-aliases/role:revoked-first")).status_code == 404
    assert store.list_session_subscriptions(first_old) == [bob_worker_first]
    assert store.list_session_subscriptions(first_new) == []
    assert store.get_session_supersession(first_old) is None

    first_msg = await _send_peer_message(auth_client, sender, first_old, "still first old")
    assert first_msg.status_code == 202, first_msg.text
    assert "redirected_from" not in first_msg.json()
    assert any("still first old" in msg for msg in runner.messages_for(first_old))
    assert runner.messages_for(first_new) == []
