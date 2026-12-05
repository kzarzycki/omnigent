"""Pool-checkout budget of the reads the web app issues when a session is opened.

Opening a session page fires the session snapshot and the sidebar list. Each
handler runs several store calls back to back; every call that checks out its
own pooled connection costs a checkout and, on Postgres, a ``pool_pre_ping``
round trip. One request should hold one connection per engine.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import httpx
import pytest
from sqlalchemy import Engine, event

from omnigent.db.utils import get_or_create_engine
from omnigent.server.session_pull_requests import PullRequestRefresher
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

OWNER = {"X-Forwarded-Email": "owner@example.test"}
ADMIN = {"X-Forwarded-Email": "admin@example.test"}
# Query strings the web chat surface sends on session open (captured from the SPA).
SNAPSHOT_QUERY = (
    "include_items=false&include_liveness=false&include_usage=false&refresh_state=true"
)
SIDEBAR_QUERY = "order=desc&sort_by=updated_at&limit=30&visibility=mine"


class CheckoutMeter:
    """Pool checkouts and dialect pre-pings observed on one engine."""

    def __init__(self) -> None:
        self.checkouts = 0
        self.pings = 0


@contextmanager
def meter_engine(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[CheckoutMeter]:
    meter = CheckoutMeter()

    def _on_checkout(_dbapi: object, _record: object, _proxy: object) -> None:
        meter.checkouts += 1

    original_ping = engine.dialect.do_ping

    def _do_ping(dbapi_connection: object) -> bool:
        meter.pings += 1
        return original_ping(dbapi_connection)

    event.listen(engine, "checkout", _on_checkout)
    monkeypatch.setattr(engine.dialect, "do_ping", _do_ping)
    try:
        yield meter
    finally:
        event.remove(engine, "checkout", _on_checkout)


async def _create_session(client: httpx.AsyncClient, title: str | None = None) -> str:
    response = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        metadata={"title": title} if title else None,
        headers=OWNER,
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


def _skip_background_pull_request_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the list's background PR refresh task out of the metered window.

    Listing an unsynced session schedules a separate refresh task with its own
    reads; it is not part of the request's read burst, but it can race into
    the meter.
    """
    monkeypatch.setattr(PullRequestRefresher, "request", lambda _self, _session_id: None)


def _assert_one_checkout(meter: CheckoutMeter, request: str) -> None:
    assert meter.checkouts >= 1, (
        f"{request}: meter saw no checkouts; attached to the wrong engine?"
    )
    assert meter.checkouts == 1, (
        f"{request} must reuse one pooled connection, took {meter.checkouts} checkouts "
        f"({meter.pings} pre-ping round trips)"
    )
    assert meter.pings <= 1, f"{request} paid {meter.pings} pre-ping round trips for one request"


@pytest.mark.asyncio
async def test_session_snapshot_read_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _create_session(auth_client)
    request = f"/v1/sessions/{session_id}?{SNAPSHOT_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_snapshot_read_costs_one_checkout_for_admin(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin's access check skips the conversation read, so the snapshot reads it."""
    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    request = f"/v1/sessions/{session_id}?{SNAPSHOT_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=ADMIN)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_sidebar_list_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_id = await _create_session(auth_client)
    _skip_background_pull_request_refresh(monkeypatch)
    request = f"/v1/sessions?{SIDEBAR_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["data"]] == [session_id]
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_sidebar_search_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidebar search shares the checkout too, including the Postgres statement timeout."""
    session_id = await _create_session(auth_client, title="budget search target")
    await _create_session(auth_client, title="unrelated")
    _skip_background_pull_request_refresh(monkeypatch)
    request = f"/v1/sessions?{SIDEBAR_QUERY}&search_query=budget"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert [row["id"] for row in response.json()["data"]] == [session_id]
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_sidebar_list_costs_one_checkout_across_batches(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every per-batch enrichment read shares the request's one checkout."""
    from omnigent.server.routes.sessions import routes_core

    first_id = await _create_session(auth_client)
    second_id = await _create_session(auth_client)
    _skip_background_pull_request_refresh(monkeypatch)
    monkeypatch.setattr(routes_core, "_SESSION_LIST_BATCH_SIZE", 1)
    request = f"/v1/sessions?{SIDEBAR_QUERY}"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=OWNER)

    assert response.status_code == 200, response.text
    assert {row["id"] for row in response.json()["data"]} == {first_id, second_id}
    _assert_one_checkout(meter, f"GET {request} in one-row batches")


@pytest.mark.asyncio
async def test_session_snapshot_read_with_overlays_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Snapshot with items, liveness, usage, and pending-elicitation lookup uses one checkout."""
    from omnigent.runtime import pending_elicitations
    from omnigent.server import session_live_state

    session_id = await _create_session(auth_client)
    other_session_id = await _create_session(auth_client)
    # Use restore() to seed the in-memory index without firing background
    # subscription/count-persist tasks that would race into the meter.
    pending_elicitations.restore(
        other_session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_budget_probe",
            "params": {"mode": "form", "message": "Confirm?"},
        },
    )
    session_live_state.submit("drain", lambda: None).result(timeout=5)
    request = (
        f"/v1/sessions/{session_id}"
        "?include_items=true&include_liveness=true&include_usage=true&refresh_state=true"
    )
    try:
        with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
            response = await auth_client.get(request, headers=OWNER)
    finally:
        pending_elicitations.reset_for_tests()

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request}")


@pytest.mark.asyncio
async def test_session_snapshot_overlays_without_prefetch_share_one_checkout(
    auth_app: object,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_get_session_snapshot`` without ``prefetched`` shares one checkout across overlays."""
    from fastapi import FastAPI

    from omnigent.runtime import pending_elicitations
    from omnigent.server import session_live_state
    from omnigent.server.routes._sessions.orchestration import _get_session_snapshot
    from omnigent.server.routes.sessions import SessionLiveness
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    assert isinstance(auth_app, FastAPI)
    session_id = await _create_session(auth_client)
    other_session_id = await _create_session(auth_client)
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    conv = conv_store.get_conversation(session_id)
    assert conv is not None
    assert conv.agent_id is not None
    agent = agent_store.get(conv.agent_id)
    assert agent is not None

    def _liveness(ids: list[str]) -> dict[str, SessionLiveness]:
        conv_store.get_session_connectivity(ids)
        return {sid: SessionLiveness(runner_online=True, host_online=None) for sid in ids}

    pending_elicitations.restore(
        other_session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_overlay_probe",
            "params": {"mode": "form", "message": "Confirm?"},
        },
    )
    session_live_state.submit("drain", lambda: None).result(timeout=5)
    try:
        with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
            snapshot = await _get_session_snapshot(
                conv_store,
                session_id,
                permission_level=3,
                conversation=conv,
                agent=agent,
                liveness_lookup=_liveness,
                include_items=False,
                include_live_status=False,
                include_usage=True,
                viewer_id=OWNER["X-Forwarded-Email"],
            )
    finally:
        pending_elicitations.reset_for_tests()

    assert snapshot.id == session_id
    _assert_one_checkout(meter, "_get_session_snapshot overlays (no prefetch)")

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as agent_meter:
        fetched = agent_store.get(conv.agent_id)
    assert fetched is not None
    _assert_one_checkout(agent_meter, "SqlAlchemyAgentStore.get")


@pytest.mark.asyncio
async def test_session_updates_watch_costs_one_checkout(
    auth_app: object,
    auth_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``WS /v1/sessions/updates`` watch rescan shares one checkout across all reads."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    assert isinstance(auth_app, FastAPI)
    first_id = await _create_session(auth_client)
    second_id = await _create_session(auth_client)
    _skip_background_pull_request_refresh(monkeypatch)

    with TestClient(auth_app).websocket_connect("/v1/sessions/updates", headers=OWNER) as ws:
        with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
            ws.send_json({"type": "watch", "session_ids": [first_id, second_id]})
            frame = ws.receive_json()

    assert frame["type"] == "snapshot"
    assert {item["id"] for item in frame["items"]} == {first_id, second_id}
    _assert_one_checkout(meter, "WS /v1/sessions/updates watch")


@pytest.mark.asyncio
async def test_session_pull_requests_list_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /v1/sessions/{id}/pull-requests`` shares one checkout across auth and PR read."""
    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    request = f"/v1/sessions/{session_id}/pull-requests"

    for label, headers in (("owner", OWNER), ("admin", ADMIN)):
        with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
            response = await auth_client.get(request, headers=headers)
        assert response.status_code == 200, response.text
        _assert_one_checkout(meter, f"GET {request} ({label})")


@pytest.mark.asyncio
async def test_session_labels_read_costs_one_checkout_for_admin(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /v1/sessions/{id}/labels`` shares one checkout even when admin skips conv fetch."""
    session_id = await _create_session(auth_client)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ADMIN["X-Forwarded-Email"], is_admin=True)
    request = f"/v1/sessions/{session_id}/labels"

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        response = await auth_client.get(request, headers=ADMIN)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == session_id
    _assert_one_checkout(meter, f"GET {request} (admin)")


@pytest.mark.asyncio
async def test_get_conversations_costs_one_checkout(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``SqlAlchemyConversationStore.get_conversations`` shares one checkout across conv + meta."""
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    session_id = await _create_session(auth_client)
    store = SqlAlchemyConversationStore(db_uri)

    with meter_engine(get_or_create_engine(db_uri), monkeypatch) as meter:
        rows = store.get_conversations([session_id])

    assert session_id in rows
    _assert_one_checkout(meter, "SqlAlchemyConversationStore.get_conversations")
