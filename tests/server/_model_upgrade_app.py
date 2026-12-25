"""An app with one connected host, for the model-upgrade tests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.configuration_profile import ConfigurationSave, PortableConfiguration
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.model_upgrade import ModelUpgrades
from omnigent.server.routes._sessions import helpers
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore

OWNER = "alice@example.com"
OTHER = "bob@example.com"
HOST = "6b9c07bfb42f687d53af44f018adebec"
AGENT = "880b5afda28ad55ff74cbeb9b5fc67fb"
CLAUDE_LABELS = {"omnigent.wrapper": "claude-code-native-ui"}


def catalog(
    opus: str = "claude-opus-5-1", sonnet: str = "claude-sonnet-5"
) -> list[dict[str, Any]]:
    """A host's Claude picker rows, with the 1M variant of Opus."""
    return [
        {"id": "opus", "model": opus, "displayName": "Opus", "isDefault": True},
        {"id": "opus[1m]", "model": f"{opus}[1m]", "displayName": "Opus (1M context)"},
        {"id": "sonnet", "model": sonnet, "displayName": "Sonnet"},
    ]


class UpgradeApp:
    """The app, its stores, and a host whose catalog and runner the test controls."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        uri = f"sqlite:///{tmp_path / 'upgrade.db'}"
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        agents = SqlAlchemyAgentStore(uri)
        files = SqlAlchemyFileStore(uri)
        cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
        self.sessions = SqlAlchemyConversationStore(uri)
        self.inbox = SqlAlchemyInboxItemStore(uri)
        self.preferences = SqlAlchemyPreferenceStore(uri, authority_id="test-authority")
        self.permissions = SqlAlchemyPermissionStore(uri)
        self.hosts = HostStore(uri)
        self.rows = catalog("claude-opus-5")
        self.runner: httpx.AsyncClient | None = None
        init_runtime(
            conversation_store=self.sessions,
            agent_store=agents,
            agent_cache=cache,
            file_store=files,
            artifact_store=artifacts,
        )
        agents.create(AGENT, "claude", "unused")
        self.hosts.upsert_on_connect(HOST, "laptop", OWNER)
        for user in (OWNER, OTHER):
            self.permissions.ensure_user(user)
        self.app = create_app(
            agent_store=agents,
            file_store=files,
            conversation_store=self.sessions,
            artifact_store=artifacts,
            agent_cache=cache,
            permission_store=self.permissions,
            auth_provider=UnifiedAuthProvider(source="header"),
            host_store=self.hosts,
            inbox_item_store=self.inbox,
            preference_store=self.preferences,
        )
        self.upgrades: ModelUpgrades = self.app.state.model_upgrades

        async def host_rows(host_id: str, _harness: str) -> list[dict[str, Any]]:
            assert host_id == HOST
            return self.rows

        async def runner(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient | None:
            return self.runner

        monkeypatch.setattr(helpers, "_host_model_options_via_registry", host_rows)
        monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", runner)
        monkeypatch.setattr(self.app.state.host_registry, "online_host_ids", lambda: [HOST])

    def restart(self) -> ModelUpgrades:
        """A fresh service over the same stores, as after a server restart."""
        old = self.upgrades
        self.upgrades = ModelUpgrades(
            inbox=old._inbox,
            conversation_store=old._conversations,
            host_store=old._hosts,
            host_registry=old._registry,
            runner_router=old._runner_router,
            preference_store=old._preferences,
            preference_policy=old._preference_policy,
            single_user=old._single_user,
        )
        return self.upgrades

    def session(
        self,
        title: str,
        *,
        override: str | None = None,
        reported: str | None = None,
        owner: str = OWNER,
        labels: dict[str, str] | None = None,
        status: str | None = None,
        parent: str | None = None,
    ) -> str:
        """Create a Claude terminal session on the host; returns its id."""
        conv = self.sessions.create_conversation(
            kind="sub_agent" if parent else "default",
            title=title,
            parent_conversation_id=parent,
            agent_id=AGENT,
            host_id=HOST,
            workspace="/tmp/work",
            labels=labels or CLAUDE_LABELS,
            model_override=override,
        )
        self.permissions.grant(owner, conv.id, LEVEL_OWNER)
        if reported is not None:
            self.sessions.update_conversation(conv.id, reported_model=reported)
        if status is not None:
            helpers._session_status_cache[conv.id] = status
        return conv.id

    def override(self, session_id: str) -> str | None:
        """The session's saved model."""
        conv = self.sessions.get_conversation(session_id)
        assert conv is not None
        return conv.model_override

    def save_default(self, model: str, harness: str = "claude-native") -> None:
        """Save the owner's new-session defaults."""
        current = self.preferences.read_configuration(user_id=OWNER)
        self.preferences.save_configuration(
            ConfigurationSave(
                identity=current.identity,
                expected_revision=current.revision,
                configuration=PortableConfiguration(model=model, default_harness=harness),
            ),
            user_id=OWNER,
        )

    def default(self) -> str | None:
        """The owner's saved new-session model."""
        saved = self.preferences.read_configuration(user_id=OWNER).configuration
        return saved.model if saved is not None else None

    async def release(self, rows: list[dict[str, Any]] | None = None) -> None:
        """The host's catalog refreshes, by default to one with a newer Opus."""
        self.rows = rows or catalog()
        await self.upgrades.observe(HOST, self.rows)

    def cards(self, user: str = OWNER) -> list[Any]:
        """The user's model-upgrade cards, newest first."""
        items, _ = self.inbox.list_for_user(user)
        return [item for item in items if item.topic == "model-upgrade"]

    async def answer(self, item_id: str, decision: str, **headers: str) -> httpx.Response:
        """Answer a card over HTTP and let the background switches settle."""
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                f"/v1/model-upgrades/{item_id}",
                json={"decision": decision},
                headers={
                    "Origin": "http://test",
                    "X-Forwarded-Email": OWNER,
                    **headers,
                },
            )
        await asyncio.wait_for(self.upgrades.drain(), timeout=10)
        return response
