"""Tests for the caller-scoped settings routes (``/v1/settings``)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

ROUTE = "/v1/settings/session-title-instructions"
THINKING_ROUTE = "/v1/settings/thinking-summaries"
BADGE_ROUTE = "/v1/settings/inbox-badge"
ALICE = "alice@example.com"
BOB = "bob@example.com"


def _as_user(user: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user}


@pytest.fixture()
def multi_user_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )


@pytest_asyncio.fixture()
async def multi_user_client(multi_user_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=multi_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_single_user_round_trip(client: httpx.AsyncClient) -> None:
    initial = await client.get(ROUTE)
    assert initial.status_code == 200
    assert initial.json() == {"instructions": None, "max_chars": 4000}

    saved = await client.put(ROUTE, json={"instructions": "  Start with an emoji.\n"})
    assert saved.status_code == 200
    assert saved.json() == {"instructions": "Start with an emoji.", "max_chars": 4000}
    assert (await client.get(ROUTE)).json()["instructions"] == "Start with an emoji."

    cleared = await client.put(ROUTE, json={"instructions": "   "})
    assert cleared.json()["instructions"] is None
    assert (await client.get(ROUTE)).json()["instructions"] is None


async def test_rejects_instructions_over_limit(client: httpx.AsyncClient) -> None:
    await client.put(ROUTE, json={"instructions": "Keep me."})

    response = await client.put(ROUTE, json={"instructions": "x" * 4001})

    assert response.status_code == 400
    assert "4000 characters" in response.text
    assert (await client.get(ROUTE)).json()["instructions"] == "Keep me."


async def test_accepts_limit_after_stripping(client: httpx.AsyncClient) -> None:
    response = await client.put(ROUTE, json={"instructions": "  " + "x" * 4000 + "  "})

    assert response.status_code == 200
    assert response.json()["instructions"] == "x" * 4000


@pytest.mark.parametrize(
    "body",
    [{}, {"instructions": 7}, {"instructions": "ok", "extra": True}],
)
async def test_rejects_malformed_body(client: httpx.AsyncClient, body: dict[str, object]) -> None:
    assert (await client.put(ROUTE, json=body)).status_code == 422


async def test_info_advertises_capability(client: httpx.AsyncClient) -> None:
    info = await client.get("/v1/info")

    assert info.json()["session_title_instructions"] is True
    assert info.json()["thinking_summaries"] is True


async def test_settings_are_private_to_each_user(multi_user_client: httpx.AsyncClient) -> None:
    await multi_user_client.put(
        ROUTE, json={"instructions": "Alice rule."}, headers=_as_user(ALICE)
    )

    alice = await multi_user_client.get(ROUTE, headers=_as_user(ALICE))
    bob = await multi_user_client.get(ROUTE, headers=_as_user(BOB))

    assert alice.json()["instructions"] == "Alice rule."
    assert bob.json()["instructions"] is None


async def test_requires_authenticated_user(multi_user_client: httpx.AsyncClient) -> None:
    assert (await multi_user_client.get(ROUTE)).status_code == 401
    assert (await multi_user_client.put(ROUTE, json={"instructions": "x"})).status_code == 401


async def test_thinking_summaries_round_trip(client: httpx.AsyncClient) -> None:
    assert (await client.get(THINKING_ROUTE)).json() == {"enabled": False}

    saved = await client.put(THINKING_ROUTE, json={"enabled": True})
    assert saved.status_code == 200
    assert saved.json() == {"enabled": True}
    assert (await client.get(THINKING_ROUTE)).json() == {"enabled": True}

    assert (await client.put(THINKING_ROUTE, json={"enabled": False})).json() == {"enabled": False}
    assert (await client.get(THINKING_ROUTE)).json() == {"enabled": False}


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}, {"enabled": True, "extra": 1}])
async def test_thinking_summaries_rejects_malformed_body(
    client: httpx.AsyncClient, body: dict[str, object]
) -> None:
    assert (await client.put(THINKING_ROUTE, json=body)).status_code == 422


async def test_thinking_summaries_are_private_to_each_user(
    multi_user_client: httpx.AsyncClient,
) -> None:
    await multi_user_client.put(THINKING_ROUTE, json={"enabled": True}, headers=_as_user(ALICE))

    alice = await multi_user_client.get(THINKING_ROUTE, headers=_as_user(ALICE))
    bob = await multi_user_client.get(THINKING_ROUTE, headers=_as_user(BOB))

    assert alice.json() == {"enabled": True}
    assert bob.json() == {"enabled": False}


async def test_thinking_summaries_require_authenticated_user(
    multi_user_client: httpx.AsyncClient,
) -> None:
    assert (await multi_user_client.get(THINKING_ROUTE)).status_code == 401
    assert (await multi_user_client.put(THINKING_ROUTE, json={"enabled": True})).status_code == 401


def _multi_user_app(
    db_uri: str, tmp_path: Path, server_config: dict[str, object] | None = None
) -> FastAPI:
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        server_config=server_config,
    )


@pytest_asyncio.fixture()
async def badge_default_client(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A multi-user server whose setup default is ``approvals_only``."""
    monkeypatch.delenv("OMNIGENT_INBOX_BADGE", raising=False)
    app = _multi_user_app(db_uri, tmp_path, {"inbox_badge": "approvals_only"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def test_inbox_badge_round_trip(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_INBOX_BADGE", raising=False)
    # No stored choice: the setup default (upstream's ``all``) applies.
    assert (await client.get(BADGE_ROUTE)).json() == {
        "mode": None,
        "default": "all",
        "effective": "all",
    }

    saved = await client.put(BADGE_ROUTE, json={"mode": "approvals_only"})
    assert saved.status_code == 200
    assert saved.json() == {
        "mode": "approvals_only",
        "default": "all",
        "effective": "approvals_only",
    }
    assert (await client.get(BADGE_ROUTE)).json()["effective"] == "approvals_only"

    cleared = await client.put(BADGE_ROUTE, json={"mode": None})
    assert cleared.json() == {"mode": None, "default": "all", "effective": "all"}
    assert (await client.get(BADGE_ROUTE)).json()["mode"] is None


@pytest.mark.parametrize(
    "body", [{}, {"mode": "questions"}, {"mode": True}, {"mode": "all", "extra": 1}]
)
async def test_inbox_badge_rejects_malformed_body(
    client: httpx.AsyncClient, body: dict[str, object]
) -> None:
    assert (await client.put(BADGE_ROUTE, json=body)).status_code == 422


async def test_inbox_badge_setup_default_applies_until_the_user_chooses(
    badge_default_client: httpx.AsyncClient,
) -> None:
    alice = _as_user(ALICE)
    assert (await badge_default_client.get(BADGE_ROUTE, headers=alice)).json() == {
        "mode": None,
        "default": "approvals_only",
        "effective": "approvals_only",
    }

    # The user's own choice overrides the setup default.
    saved = await badge_default_client.put(BADGE_ROUTE, json={"mode": "all"}, headers=alice)
    assert saved.json() == {"mode": "all", "default": "approvals_only", "effective": "all"}

    # Clearing the choice follows the setup default again.
    cleared = await badge_default_client.put(BADGE_ROUTE, json={"mode": None}, headers=alice)
    assert cleared.json()["effective"] == "approvals_only"


async def test_inbox_badge_is_private_to_each_user(
    badge_default_client: httpx.AsyncClient,
) -> None:
    await badge_default_client.put(BADGE_ROUTE, json={"mode": "all"}, headers=_as_user(ALICE))

    alice = await badge_default_client.get(BADGE_ROUTE, headers=_as_user(ALICE))
    bob = await badge_default_client.get(BADGE_ROUTE, headers=_as_user(BOB))

    assert alice.json()["effective"] == "all"
    assert bob.json()["mode"] is None
    assert bob.json()["effective"] == "approvals_only"


async def test_inbox_badge_requires_authenticated_user(
    multi_user_client: httpx.AsyncClient,
) -> None:
    assert (await multi_user_client.get(BADGE_ROUTE)).status_code == 401
    assert (await multi_user_client.put(BADGE_ROUTE, json={"mode": "all"})).status_code == 401


async def test_info_reports_the_inbox_badge_default_all_when_unset(
    multi_user_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_INBOX_BADGE", raising=False)
    info = (await multi_user_client.get("/v1/info")).json()

    assert info["inbox_badge_default"] == "all"
    assert info["inbox_badge_setting"] is True


async def test_info_reports_the_configured_inbox_badge_default(
    badge_default_client: httpx.AsyncClient,
) -> None:
    info = (await badge_default_client.get("/v1/info")).json()

    assert info["inbox_badge_default"] == "approvals_only"
    assert info["inbox_badge_setting"] is True
