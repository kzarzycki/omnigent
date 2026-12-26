"""Integration tests for cross-agent / cloud-to-host session moves (#3839)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import tarfile
from pathlib import Path
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, WRAPPER_LABEL_KEY
from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.scripted_host_policy import HostRule, ScriptedHostPolicy
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    SEED_ORIGIN_CWD_LABEL_KEY,
    SEED_ORIGIN_HOST_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.budgets import budget
from tests.server.helpers import websocket_scope

pytestmark = pytest.mark.asyncio

_HOST_A = "11111111111111111111111111111111"
_HOST_B = "22222222222222222222222222222222"


class _HeaderAuth(AuthProvider):
    """Test auth provider reading caller identity from X-Test-User."""

    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user", "alice@example.com")


def _make_bundle_tar(name: str, harness: str) -> bytes:
    """Create a minimal agent bundle tarball with a given harness."""
    buf = io.BytesIO()
    yaml_text = (
        f"spec_version: 1\n"
        f"name: {name}\n"
        f"executor:\n"
        f"  type: omnigent\n"
        f"  config:\n"
        f"    harness: {harness}\n"
    )
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = yaml_text.encode("utf-8")
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _register_agent(
    agent_store: SqlAlchemyAgentStore,
    artifact_store: LocalArtifactStore,
    *,
    name: str,
    harness: str,
) -> str:
    import uuid

    agent_id = uuid.uuid4().hex
    bundle_bytes = _make_bundle_tar(name, harness)
    bundle_loc = f"{agent_id}/bundle.tar.gz"
    artifact_store.put(bundle_loc, bundle_bytes)
    agent = agent_store.create(
        agent_id=agent_id,
        name=name,
        bundle_location=bundle_loc,
    )
    return agent.id


async def _connect_host(
    app: FastAPI,
    registry: HostRegistry,
    host_id: str,
    name: str,
    configured_harnesses: dict[str, bool | str],
) -> ApplicationCommunicator:
    comm = ApplicationCommunicator(app, websocket_scope(f"/v1/hosts/{host_id}/tunnel"))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(1.0))
    assert accepted["type"] == "websocket.accept"
    hello = encode_host_frame(
        HostHelloFrame(
            version="0.30.0",
            frame_protocol_version=1,
            name=name,
            configured_harnesses=configured_harnesses,
            capabilities=[],
        )
    )
    await comm.send_input({"type": "websocket.receive", "text": hello})
    for _ in range(50):
        if registry.get(host_id) is not None:
            break
        await asyncio.sleep(0.02)
    assert registry.get(host_id) is not None
    return comm


async def _drive_host_launch_ack(
    comm: ApplicationCommunicator,
    *,
    status: str = "started",
    error: str | None = None,
) -> dict[str, Any]:
    """Receive one host.launch_runner frame and reply with result."""
    while True:
        msg = await comm.receive_output(timeout=budget(5.0))
        assert msg["type"] == "websocket.send"
        frame = decode_host_frame(msg["text"])
        if isinstance(frame, HostStatFrame):
            # Reply to workspace stat validation as an existing directory.
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(
                        HostStatResultFrame(
                            request_id=frame.request_id,
                            status="ok",
                            exists=True,
                            type="directory",
                            canonical_path=frame.path,
                        )
                    ),
                }
            )
            continue
        if isinstance(frame, HostLaunchRunnerFrame):
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(
                        HostLaunchRunnerResultFrame(
                            request_id=frame.request_id,
                            status=status,
                            error=error,
                        )
                    ),
                }
            )
            return {
                "harness": frame.harness,
                "workspace": frame.workspace,
                "session_id": frame.session_id,
            }


def _build_move_app(
    db_uri: str,
    tmp_path: Path,
    *,
    features: str = "session_agent_move",
    scripted_host_policy: ScriptedHostPolicy | None = None,
) -> dict[str, Any]:
    flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    registry.launch_authorizer = host_store.admit_launch
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")

    auth = _HeaderAuth()
    app = FastAPI()
    app.state.feature_flags = flags
    app.state.scripted_host_policy = scripted_host_policy
    app.include_router(
        create_host_tunnel_router(registry, host_store, auth_provider=auth), prefix="/v1"
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=perm_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
            feature_flags=flags,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def _handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return {
        "app": app,
        "registry": registry,
        "host_store": host_store,
        "conv_store": conv_store,
        "perm_store": perm_store,
        "agent_store": agent_store,
        "artifact_store": artifact_store,
        "flags": flags,
    }


async def test_session_agent_move_feature_flag_on_by_default_and_disableable(
    db_uri: str, tmp_path: Path
) -> None:
    default_env = _build_move_app(db_uri, tmp_path, features="")
    assert default_env["flags"].enabled(Feature.SESSION_AGENT_MOVE)
    assert default_env["flags"].frontend_dict()["session_agent_move"] is True

    env = _build_move_app(db_uri, tmp_path, features="-session_agent_move")
    assert not env["flags"].enabled(Feature.SESSION_AGENT_MOVE)
    assert env["flags"].frontend_dict()["session_agent_move"] is False

    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="agy-cloud", harness="acp:agy-cloud"
    )
    ag_native = _register_agent(
        env["agent_store"],
        env["artifact_store"],
        name="antigravity-native",
        harness="antigravity-native",
    )
    env["host_store"].upsert_on_connect(_HOST_A, "host-a", "alice@example.com")
    conv = env["conv_store"].create_conversation(
        title="cloud session", agent_id=ag_cloud, host_id=_HOST_A, workspace="/repo"
    )
    env["perm_store"].grant("alice@example.com", conv.id, LEVEL_OWNER)

    async with AsyncClient(transport=ASGITransport(app=env["app"]), base_url="http://test") as c:
        resp = await c.post(
            f"/v1/hosts/{_HOST_A}/runners",
            json={"session_id": conv.id, "workspace": "/repo", "agent_id": ag_native},
        )
    assert resp.status_code == 403
    assert "session_agent_move" in resp.json()["error"]["message"]


async def test_cross_agent_move_clears_stale_state_stamps_seed_and_preserves_subscriptions(
    db_uri: str, tmp_path: Path
) -> None:
    env = _build_move_app(db_uri, tmp_path, features="session_agent_move")
    assert env["flags"].frontend_dict()["session_agent_move"] is True

    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="agy-cloud", harness="acp:agy-cloud"
    )
    ag_native = _register_agent(
        env["agent_store"],
        env["artifact_store"],
        name="antigravity-native",
        harness="antigravity-native",
    )
    env["host_store"].upsert_on_connect(_HOST_A, "cloud-bridge", "alice@example.com")
    env["host_store"].upsert_on_connect(_HOST_B, "local-workstation", "alice@example.com")

    parent = env["conv_store"].create_conversation(title="orchestrator", agent_id=ag_cloud)
    conv = env["conv_store"].create_conversation(
        title="worker",
        agent_id=ag_cloud,
        host_id=_HOST_A,
        workspace="/old/repo",
        model_override="old-cloud-model",
        terminal_launch_args=["--stale-flag", "123"],
        labels={"omnigent.acp.permission_mode": "auto"},
    )
    env["conv_store"].set_external_session_id(conv.id, "acp-ext-999")
    env["perm_store"].grant("alice@example.com", parent.id, LEVEL_OWNER)
    env["perm_store"].grant("alice@example.com", conv.id, LEVEL_OWNER)
    env["conv_store"].add_session_subscription(parent.id, conv.id)

    comm_b = await _connect_host(
        env["app"],
        env["registry"],
        _HOST_B,
        "local-workstation",
        {"antigravity-native": True, "acp:agy-cloud": False},
    )
    try:
        ack_task = asyncio.create_task(_drive_host_launch_ack(comm_b))
        async with AsyncClient(
            transport=ASGITransport(app=env["app"]), base_url="http://test"
        ) as c:
            resp = await c.post(
                f"/v1/hosts/{_HOST_B}/runners",
                json={
                    "session_id": conv.id,
                    "workspace": "/new/repo",
                    "agent_id": ag_native,
                    "model": "gemini-pro",
                },
            )
        if resp.status_code != 200:
            ack_task.cancel()
        assert resp.status_code == 200, resp.text
        launched = await ack_task
        body = resp.json()
        assert body["status"] == "launching"
        assert body["agent_id"] == ag_native
        assert launched["harness"] == "antigravity-native"
        assert launched["workspace"] == "/new/repo"

        updated = env["conv_store"].get_conversation(conv.id)
        assert updated is not None
        assert updated.id == conv.id
        assert updated.agent_id == ag_native
        assert updated.host_id == _HOST_B
        assert updated.workspace == "/new/repo"
        assert updated.model_override == "gemini-pro"
        # Stale harness resume state & launch args cleared.
        assert updated.external_session_id is None
        assert updated.terminal_launch_args == []
        assert "omnigent.acp.permission_mode" not in updated.labels
        assert updated.labels.get(WRAPPER_LABEL_KEY) == "antigravity-native-ui"
        assert updated.labels.get(UI_MODE_LABEL_KEY) == "terminal"
        # Seed origin stamped from previous binding.
        assert updated.labels.get(SEED_ORIGIN_HOST_LABEL_KEY) == _HOST_A
        assert updated.labels.get(SEED_ORIGIN_CWD_LABEL_KEY) == "/old/repo"

        # Subscriptions remain intact.
        subs = env["conv_store"].list_session_subscribers(conv.id)
        assert subs == [parent.id]

        # Timeline notice appended.
        items = env["conv_store"].list_items(conv.id).data
        notices = [it for it in items if getattr(it.data, "code", None) == "session_agent_moved"]
        assert len(notices) == 1
        assert "agy-cloud" in notices[0].data.message
        assert "antigravity-native" in notices[0].data.message
    finally:
        with contextlib.suppress(Exception):
            await comm_b.disconnect()


async def test_same_host_agent_move_stamps_seed_origin_and_clears_model_when_omitted(
    db_uri: str, tmp_path: Path
) -> None:
    env = _build_move_app(db_uri, tmp_path, features="session_agent_move")
    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="claude-cloud", harness="acp:claude-cloud"
    )
    ag_native = _register_agent(
        env["agent_store"], env["artifact_store"], name="claude-native", harness="claude-native"
    )
    env["host_store"].upsert_on_connect(_HOST_A, "workstation", "alice@example.com")
    conv = env["conv_store"].create_conversation(
        title="same-host",
        agent_id=ag_cloud,
        host_id=_HOST_A,
        workspace="/repo",
        model_override="cloud-only-model",
    )
    env["perm_store"].grant("alice@example.com", conv.id, LEVEL_OWNER)

    comm_a = await _connect_host(
        env["app"],
        env["registry"],
        _HOST_A,
        "workstation",
        {"acp:claude-cloud": True, "claude-native": True},
    )
    try:
        ack_task = asyncio.create_task(_drive_host_launch_ack(comm_a))
        async with AsyncClient(
            transport=ASGITransport(app=env["app"]), base_url="http://test"
        ) as c:
            resp = await c.post(
                f"/v1/hosts/{_HOST_A}/runners",
                json={"session_id": conv.id, "workspace": "/repo", "agent_id": ag_native},
            )
        if resp.status_code != 200:
            ack_task.cancel()
        assert resp.status_code == 200, resp.text
        await ack_task
        updated = env["conv_store"].get_conversation(conv.id)
        assert updated is not None
        assert updated.agent_id == ag_native
        assert updated.model_override is None
        assert updated.labels.get(SEED_ORIGIN_HOST_LABEL_KEY) == _HOST_A
        assert updated.labels.get(SEED_ORIGIN_CWD_LABEL_KEY) == "/repo"
    finally:
        with contextlib.suppress(Exception):
            await comm_a.disconnect()


async def test_move_rejects_subagent_sidechat_nonowner_and_unconfigured_harness(
    db_uri: str, tmp_path: Path
) -> None:
    env = _build_move_app(db_uri, tmp_path, features="session_agent_move")
    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="agy-cloud", harness="acp:agy-cloud"
    )
    ag_native = _register_agent(
        env["agent_store"], env["artifact_store"], name="claude-native", harness="claude-native"
    )
    env["host_store"].upsert_on_connect(_HOST_A, "host-a", "alice@example.com")

    parent = env["conv_store"].create_conversation(title="parent", agent_id=ag_cloud)
    sub = env["conv_store"].create_conversation(
        title="sub", agent_id=ag_cloud, parent_conversation_id=parent.id, kind="sub_agent"
    )
    side = env["conv_store"].create_conversation(
        title="side", agent_id=ag_cloud, labels={SIDE_CHAT_LABEL_KEY: "1"}
    )
    normal = env["conv_store"].create_conversation(title="normal", agent_id=ag_cloud)
    for cid in (parent.id, sub.id, side.id, normal.id):
        env["perm_store"].grant("alice@example.com", cid, LEVEL_OWNER)
    env["perm_store"].grant("bob@example.com", normal.id, LEVEL_READ)

    comm_a = await _connect_host(
        env["app"],
        env["registry"],
        _HOST_A,
        "host-a",
        {"acp:agy-cloud": True, "claude-native": False},
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=env["app"]), base_url="http://test"
        ) as c:
            # Sub-agent rejected (400).
            r_sub = await c.post(
                f"/v1/hosts/{_HOST_A}/runners",
                json={"session_id": sub.id, "workspace": "/repo", "agent_id": ag_native},
            )
            assert r_sub.status_code == 400

            # Side chat rejected (400).
            r_side = await c.post(
                f"/v1/hosts/{_HOST_A}/runners",
                json={"session_id": side.id, "workspace": "/repo", "agent_id": ag_native},
            )
            assert r_side.status_code == 400

            # Non-owner rejected (403 on host ownership).
            r_bob = await c.post(
                f"/v1/hosts/{_HOST_A}/runners",
                headers={"x-test-user": "bob@example.com"},
                json={"session_id": normal.id, "workspace": "/repo", "agent_id": ag_native},
            )
            assert r_bob.status_code in (403, 404)

            # Unconfigured harness on target host rejected (412).
            r_unconf = await c.post(
                f"/v1/hosts/{_HOST_A}/runners",
                json={"session_id": normal.id, "workspace": "/repo", "agent_id": ag_native},
            )
            assert r_unconf.status_code == 412
    finally:
        with contextlib.suppress(Exception):
            await comm_a.disconnect()


async def test_move_enforces_scripted_host_policy_for_orchestrated_callers(
    db_uri: str, tmp_path: Path
) -> None:
    policy = ScriptedHostPolicy(
        rules=(HostRule(host=_HOST_B, agents=frozenset({"antigravity-native"})),)
    )
    env = _build_move_app(
        db_uri,
        tmp_path,
        features="session_agent_move,scripted_sessions",
        scripted_host_policy=policy,
    )
    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="agy-cloud", harness="acp:agy-cloud"
    )
    ag_claude = _register_agent(
        env["agent_store"], env["artifact_store"], name="claude-native", harness="claude-native"
    )
    env["host_store"].upsert_on_connect(_HOST_A, "host-a", "alice@example.com")
    env["host_store"].upsert_on_connect(_HOST_B, "host-b", "alice@example.com")

    orchestrator = env["conv_store"].create_conversation(
        title="orch", agent_id=ag_cloud, host_id=_HOST_A, workspace="/orch"
    )
    worker = env["conv_store"].create_conversation(
        title="worker", agent_id=ag_cloud, host_id=_HOST_A, workspace="/repo"
    )
    env["perm_store"].grant("alice@example.com", worker.id, LEVEL_OWNER)

    comm_b = await _connect_host(
        env["app"],
        env["registry"],
        _HOST_B,
        "host-b",
        {"claude-native": True, "antigravity-native": True},
    )
    try:
        async with AsyncClient(
            transport=ASGITransport(app=env["app"]), base_url="http://test"
        ) as c:
            # claude-native is NOT allowed by policy on _HOST_B -> 403.
            resp = await c.post(
                f"/v1/hosts/{_HOST_B}/runners",
                headers={ORCHESTRATION_SOURCE_HEADER: orchestrator.id},
                json={"session_id": worker.id, "workspace": "/repo", "agent_id": ag_claude},
            )
            assert resp.status_code == 403
            assert "placement policy" in resp.json()["error"]["message"]
    finally:
        with contextlib.suppress(Exception):
            await comm_b.disconnect()


async def test_move_rolls_back_agent_and_host_binding_on_launch_failure(
    db_uri: str, tmp_path: Path
) -> None:
    env = _build_move_app(db_uri, tmp_path, features="session_agent_move")
    ag_cloud = _register_agent(
        env["agent_store"], env["artifact_store"], name="agy-cloud", harness="acp:agy-cloud"
    )
    ag_native = _register_agent(
        env["agent_store"],
        env["artifact_store"],
        name="antigravity-native",
        harness="antigravity-native",
    )
    env["host_store"].upsert_on_connect(_HOST_A, "host-a", "alice@example.com")
    env["host_store"].upsert_on_connect(_HOST_B, "host-b", "alice@example.com")

    conv = env["conv_store"].create_conversation(
        title="rollback-test",
        agent_id=ag_cloud,
        host_id=_HOST_A,
        workspace="/old/repo",
        model_override="orig-model",
        terminal_launch_args=["--orig-flag"],
        labels={"omnigent.acp.permission_mode": "auto"},
    )
    env["conv_store"].set_external_session_id(conv.id, "orig-ext-id")
    env["perm_store"].grant("alice@example.com", conv.id, LEVEL_OWNER)

    comm_b = await _connect_host(
        env["app"],
        env["registry"],
        _HOST_B,
        "host-b",
        {"antigravity-native": True},
    )
    try:
        ack_task = asyncio.create_task(
            _drive_host_launch_ack(comm_b, status="failed", error="spawn crashed")
        )
        async with AsyncClient(
            transport=ASGITransport(app=env["app"]), base_url="http://test"
        ) as c:
            resp = await c.post(
                f"/v1/hosts/{_HOST_B}/runners",
                json={
                    "session_id": conv.id,
                    "workspace": "/new/repo",
                    "agent_id": ag_native,
                    "model": "new-model",
                },
            )
        if resp.status_code != 502:
            ack_task.cancel()
        assert resp.status_code == 502, resp.text
        await ack_task

        restored = env["conv_store"].get_conversation(conv.id)
        assert restored is not None
        assert restored.agent_id == ag_cloud
        assert restored.host_id == _HOST_A
        assert restored.workspace == "/old/repo"
        assert restored.runner_id is None
        assert restored.model_override == "orig-model"
        assert restored.external_session_id == "orig-ext-id"
        assert restored.terminal_launch_args == ["--orig-flag"]
        assert restored.labels.get("omnigent.acp.permission_mode") == "auto"
        assert WRAPPER_LABEL_KEY not in restored.labels
        assert SEED_ORIGIN_HOST_LABEL_KEY not in restored.labels
        assert SEED_ORIGIN_CWD_LABEL_KEY not in restored.labels
    finally:
        with contextlib.suppress(Exception):
            await comm_b.disconnect()
