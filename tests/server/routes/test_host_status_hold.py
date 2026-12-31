"""``GET /v1/hosts/{id}?wait_s=`` is woken by the host connecting."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from omnigent.host.frames import HostHelloFrame
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async


@pytest.mark.asyncio
@pytest.mark.parametrize("connects_here", [True, False], ids=["this-replica", "another-replica"])
async def test_host_status_hold_ends_when_the_host_connects(
    db_uri: str, connects_here: bool
) -> None:
    """A held ``GET /v1/hosts/{id}`` waits out "not found" and answers once the
    host is online, also when only the shared database shows the connection."""
    # The host's running sessions come from this process-wide cache; start without
    # the ones earlier tests left in it.
    _session_status_cache.clear()
    registry, host_store = HostRegistry(), HostStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_hosts_router(registry, host_store, SqlAlchemyConversationStore(db_uri)),
        prefix="/v1",
    )
    host_id = "a4c07bfb42f687d53af44f018adebee4"  # pragma: allowlist secret
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        held = asyncio.create_task(client.get(f"/v1/hosts/{host_id}", params={"wait_s": 5.0}))
        await poll_until_async(lambda: registry.connected._waiters)
        assert not held.done()
        host_store.upsert_on_connect(host_id, "laptop", "local")
        if connects_here:
            registry.register(
                host_id,
                type("FakeWS", (), {})(),
                HostHelloFrame(version="0.1.0", frame_protocol_version=1, name="laptop"),
                owner="local",
            )
        response = await held
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "online"
