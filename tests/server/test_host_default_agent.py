"""Tests for per-host default agent configuration, API, and session resolution."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from omnigent.db.utils import builtin_agent_id
from omnigent.host.frames import HostHelloFrame, decode_host_frame, encode_host_frame
from omnigent.host.identity import load_default_agent, save_default_agent
from omnigent.runner.tool_dispatch import _execute_session_create
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider
from omnigent.server.host_default_agent import resolve_host_default_agent_id
from omnigent.session_create_cli import resolve_agent_id
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


class _HeaderAuthProvider(AuthProvider):
    """Minimal auth provider that reads ``X-Test-User`` for ownership checks."""

    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("X-Test-User")


def _new_host_id() -> str:
    return uuid.uuid4().hex


def test_load_and_save_default_agent(tmp_path: Path) -> None:
    """``host.default_agent`` round-trips, clears cleanly, and validates types."""
    cfg_path = tmp_path / "config.yaml"
    assert load_default_agent(cfg_path) is None

    saved = save_default_agent("  claude-cloud  ", cfg_path)
    assert saved == "claude-cloud"
    assert load_default_agent(cfg_path) == "claude-cloud"

    # Preserves other keys in config.yaml.
    raw = yaml.safe_load(cfg_path.read_text())
    raw["server"] = "https://example.test"
    raw["host"]["name"] = "bridge-1"
    cfg_path.write_text(yaml.safe_dump(raw))

    save_default_agent("codex-cloud", cfg_path)
    after = yaml.safe_load(cfg_path.read_text())
    assert after["server"] == "https://example.test"
    assert after["host"]["name"] == "bridge-1"
    assert after["host"]["default_agent"] == "codex-cloud"

    # Clearing removes the key.
    assert save_default_agent("", cfg_path) is None
    assert load_default_agent(cfg_path) is None

    # Invalid value raises ValueError.
    cfg_path.write_text(yaml.safe_dump({"host": {"default_agent": 42}}))
    with pytest.raises(ValueError, match=r"host\.default_agent"):
        load_default_agent(cfg_path)


def test_host_hello_frame_default_agent_roundtrip() -> None:
    """``HostHelloFrame.default_agent`` encodes/decodes and stays optional for older hosts."""
    frame = HostHelloFrame(
        version="0.24.0",
        frame_protocol_version=1,
        name="bridge-1",
        default_agent="claude-cloud",
    )
    decoded = decode_host_frame(encode_host_frame(frame))
    assert isinstance(decoded, HostHelloFrame)
    assert decoded.default_agent == "claude-cloud"

    # Legacy hello payload without default_agent decodes as None.
    legacy = json.dumps(
        {"kind": "host.hello", "version": "0.23.0", "frame_protocol_version": 1, "name": "old"}
    )
    decoded_legacy = decode_host_frame(legacy)
    assert isinstance(decoded_legacy, HostHelloFrame)
    assert decoded_legacy.default_agent is None


def test_host_store_default_agent_survives_restart(tmp_path: Path) -> None:
    """``default_agent`` persists across reconnects whether set by host config or owner."""
    db_uri = f"sqlite:///{tmp_path / 'hosts.db'}"
    store = HostStore(db_uri)
    host_id = _new_host_id()

    # 1. Host connects with default_agent from config.yaml.
    host = store.upsert_on_connect(
        host_id=host_id, name="bridge-1", user_id="alice", default_agent="claude-cloud"
    )
    assert host.default_agent == "claude-cloud"

    # 2. Host disconnects and reconnects without default_agent in hello: preserved.
    store.set_offline(host_id)
    reconnected = store.upsert_on_connect(
        host_id=host_id, name="bridge-1", user_id="alice", default_agent=None
    )
    assert reconnected.default_agent == "claude-cloud"

    # 3. Owner updates via set_default_agent; reconnect without config preserves it.
    updated = store.set_default_agent(host_id, "codex-cloud")
    assert updated is not None
    assert updated.default_agent == "codex-cloud"
    reconnected2 = store.upsert_on_connect(
        host_id=host_id, name="bridge-1", user_id="alice", default_agent=None
    )
    assert reconnected2.default_agent == "codex-cloud"

    # 4. Clearing sets it back to None.
    cleared = store.set_default_agent(host_id, None)
    assert cleared is not None
    assert cleared.default_agent is None


def _make_test_app(tmp_path: Path, *, with_auth: bool = False):
    db_uri = f"sqlite:///{tmp_path / 'server.db'}"
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    host_store = HostStore(db_uri)
    project_store = SqlAlchemyProjectStore(db_uri)
    agent_cache = AgentCache(artifact_store, cache_dir=tmp_path / "cache")
    return create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        host_store=host_store,
        project_store=project_store,
        auth_provider=_HeaderAuthProvider() if with_auth else None,
        default_agents_seeded=False,
    )


def test_hosts_api_get_list_and_patch_default_agent(tmp_path: Path) -> None:
    """Host list, detail, and PATCH endpoints expose and update ``default_agent``."""
    app = _make_test_app(tmp_path, with_auth=True)
    host_id = _new_host_id()
    app.state.host_store.upsert_on_connect(
        host_id=host_id, name="bridge-1", user_id="alice", default_agent="claude-cloud"
    )

    client = TestClient(app)
    # Owner sees default_agent in list and detail.
    listed = client.get("/v1/hosts", headers={"X-Test-User": "alice"})
    assert listed.status_code == 200
    assert listed.json()["hosts"][0]["default_agent"] == "claude-cloud"

    detail = client.get(f"/v1/hosts/{host_id}", headers={"X-Test-User": "alice"})
    assert detail.status_code == 200
    assert detail.json()["default_agent"] == "claude-cloud"

    # Non-owner gets 403 on PATCH.
    forbidden = client.patch(
        f"/v1/hosts/{host_id}",
        json={"default_agent": "codex-cloud"},
        headers={"X-Test-User": "bob"},
    )
    assert forbidden.status_code == 403

    # Owner can update and clear default_agent.
    patched = client.patch(
        f"/v1/hosts/{host_id}",
        json={"default_agent": "codex-cloud"},
        headers={"X-Test-User": "alice"},
    )
    assert patched.status_code == 200
    assert patched.json()["default_agent"] == "codex-cloud"

    cleared = client.patch(
        f"/v1/hosts/{host_id}",
        json={"default_agent": None},
        headers={"X-Test-User": "alice"},
    )
    assert cleared.status_code == 200
    assert cleared.json()["default_agent"] is None


@pytest.mark.asyncio
async def test_resolve_host_default_agent_id_respects_readiness(tmp_path: Path) -> None:
    """``resolve_host_default_agent_id`` resolves by name/key and checks harness readiness."""
    app = _make_test_app(tmp_path)
    host_store = app.state.host_store
    agent_store = app.state.agent_store

    cloud_agent = agent_store.create(
        agent_id=uuid.uuid4().hex,
        name="claude-cloud",
        bundle_location="",
    )
    agent_store.create(
        agent_id=builtin_agent_id("claude-native-ui"),
        name="claude-native-ui",
        bundle_location="",
    )

    # 1. Registered cloud agent resolves by name.
    h_cloud = _new_host_id()
    host_store.upsert_on_connect(
        host_id=h_cloud,
        name="bridge",
        user_id="local",
        default_agent="claude-cloud",
        configured_harnesses={"claude-native": True},
    )
    resolved = await resolve_host_default_agent_id(
        host_store=host_store,
        host_id=h_cloud,
        user_id="local",
        agent_store=agent_store,
    )
    assert resolved == cloud_agent.id

    # 2. Native agent key resolves when ready, returns None when not ready.
    h_native = _new_host_id()
    host_store.upsert_on_connect(
        host_id=h_native,
        name="laptop",
        user_id="local",
        default_agent="claude",
        configured_harnesses={"claude-native": True},
    )
    resolved_native = await resolve_host_default_agent_id(
        host_store=host_store,
        host_id=h_native,
        user_id="local",
        agent_store=agent_store,
    )
    assert resolved_native == builtin_agent_id("claude-native-ui")

    host_store.update_harness_readiness(h_native, {"claude-native": "needs-auth"})
    resolved_unready = await resolve_host_default_agent_id(
        host_store=host_store,
        host_id=h_native,
        user_id="local",
        agent_store=agent_store,
    )
    assert resolved_unready is None

    # 3. Host without default_agent returns None.
    h_none = _new_host_id()
    host_store.upsert_on_connect(host_id=h_none, name="plain", user_id="local")
    assert (
        await resolve_host_default_agent_id(
            host_store=host_store,
            host_id=h_none,
            user_id="local",
            agent_store=agent_store,
        )
        is None
    )


def test_session_create_cli_resolve_agent_id() -> None:
    """``omnigent session create --host-id`` allows omitting ``--agent``; explicit wins."""
    # Host targeted without --agent defers to server host default.
    assert resolve_agent_id(agent=None, agent_id=None, project_id=None, host_id="host_123") is None
    # Explicit --agent always wins.
    assert resolve_agent_id(
        agent="claude", agent_id=None, project_id=None, host_id="host_123"
    ) == builtin_agent_id("claude-native-ui")
    # Without --host-id and without --project-id, omitting --agent still errors.
    with pytest.raises(click.UsageError):
        resolve_agent_id(agent=None, agent_id=None, project_id=None, host_id=None)


@pytest.mark.asyncio
async def test_sys_session_create_uses_host_default_when_agent_omitted() -> None:
    """``sys_session_create(placement='host')`` without ``agent_id`` uses host default."""
    posted: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/info":
            return httpx.Response(200, json={"version": "0.24.0", "scripted_sessions": True})
        if request.method == "GET" and request.url.path.startswith("/v1/sessions/"):
            return httpx.Response(
                200,
                json={
                    "id": request.url.path.rsplit("/", 1)[-1],
                    "agent_id": "ag_caller_own",
                    "workspace": "/caller",
                },
            )
        if request.method == "GET" and request.url.path == "/v1/hosts/host_bridge":
            return httpx.Response(
                200, json={"host_id": "host_bridge", "default_agent": "claude-cloud"}
            )
        if request.method == "GET" and request.url.path == "/v1/hosts/host_plain":
            return httpx.Response(200, json={"host_id": "host_plain", "default_agent": None})
        if request.method == "POST" and request.url.path == "/v1/sessions/orchestrated/host":
            body = json.loads(request.content.decode())
            posted.append((request.url.path, body))
            return httpx.Response(
                201,
                json={
                    "id": "conv_new",
                    "agent_id": body.get("agent_id", "ag_claude_cloud"),
                    "title": "Test",
                    "status": "idle",
                },
            )
        return httpx.Response(
            404, json={"detail": f"unhandled {request.method} {request.url.path}"}
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(base_url="http://test.local", transport=transport) as client:
        # 1. Host with default_agent + omitted agent_id -> omits agent_id for server resolution.
        raw = await _execute_session_create(
            {"placement": "host", "host_id": "host_bridge", "workspace": "/repo"},
            server_client=client,
            conversation_id="conv_parent",
            publish_event=None,
        )
        result = json.loads(raw)
        assert result.get("conversation_id") == "conv_new", result
        assert result["agent_id"] == "ag_claude_cloud"
        assert "agent_id" not in posted[-1][1]
        assert posted[-1][1]["host_id"] == "host_bridge"

        # 2. Explicit agent_id always wins over host default.
        raw_explicit = await _execute_session_create(
            {
                "placement": "host",
                "host_id": "host_bridge",
                "workspace": "/repo",
                "agent_id": "ag_local_claude",
            },
            server_client=client,
            conversation_id="conv_parent",
            publish_event=None,
        )
        result_explicit = json.loads(raw_explicit)
        assert result_explicit["agent_id"] == "ag_local_claude"
        assert posted[-1][1]["agent_id"] == "ag_local_claude"

        # 3. Host without default_agent behaves identically to today (errors on omitted agent_id).
        raw_plain = await _execute_session_create(
            {"placement": "host", "host_id": "host_plain", "workspace": "/repo"},
            server_client=client,
            conversation_id="conv_parent",
            publish_event=None,
        )
        result_plain = json.loads(raw_plain)
        assert "requires exactly one of 'agent_id'" in result_plain["error"]

        # 4. Cloud caller targeting a host with default_agent uses host default, NOT own harness.
        cloud_spec = SimpleNamespace(executor=SimpleNamespace(harness_kind="acp:agy-cloud"))
        raw_cloud = await _execute_session_create(
            {"placement": "host", "host_id": "host_bridge", "workspace": "/repo"},
            server_client=client,
            conversation_id="conv_cloud_parent",
            publish_event=None,
            agent_spec=cloud_spec,
            effective_harness="acp:agy-cloud",
        )
        result_cloud = json.loads(raw_cloud)
        assert result_cloud["agent_id"] == "ag_claude_cloud"
        assert "agent_id" not in posted[-1][1]
