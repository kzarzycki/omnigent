"""An opted-in host's update request through the whole app and its tunnel."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from asgiref.testing import ApplicationCommunicator

from omnigent.host.frames import (
    CAP_SELF_UPDATE,
    SERVER_CAP_REQUEST_UPDATE,
    SERVER_CAPABILITIES_HEADER,
    HostFrame,
    HostHelloFrame,
    HostRequestUpdateFrame,
    HostUpdateFrame,
    decode_host_frame,
    encode_host_frame,
    parse_server_capabilities,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.server.helpers import websocket_scope

pytestmark = pytest.mark.asyncio

_HOST_ID = "0" * 31 + "2"
_RUNNER_ID = "runner-1"
_TARGET = "c25ddceb8000000000000000000000000000000f"  # pragma: allowlist secret


async def _send(comm: ApplicationCommunicator, frame: HostFrame) -> None:
    await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(frame)})


async def _next_update(comm: ApplicationCommunicator) -> HostUpdateFrame:
    """The next update the server sends, past any frame it sends on its own."""
    async with asyncio.timeout(budget(10.0)):
        while True:
            message = await comm.receive_output(timeout=budget(10.0))
            frame = decode_host_frame(message["text"]) if "host." in message["text"] else None
            if isinstance(frame, HostUpdateFrame):
                return frame


async def test_busy_host_waits_and_is_updated_at_a_check_after_its_turn_ends(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("OMNIGENT_DEPLOY_COMMIT", _TARGET)
    # No runner is connected here to say whether it has background work.
    monkeypatch.setattr(
        "omnigent.server.host_auto_update._old_runner_background_blocker",
        AsyncMock(return_value=None),
    )
    announced = Mock()
    monkeypatch.setattr("omnigent.server.app.announce_hosts_changed", announced)
    store = SqlAlchemyConversationStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        host_store=HostStore(db_uri),
    )
    comm = ApplicationCommunicator(app, websocket_scope(f"/v1/hosts/{_HOST_ID}/tunnel"))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=budget(5.0))
    advertised = dict(accepted["headers"])[SERVER_CAPABILITIES_HEADER.lower().encode()].decode()
    assert SERVER_CAP_REQUEST_UPDATE in parse_server_capabilities(advertised)
    await _send(
        comm,
        HostHelloFrame(
            version="0.24.0",
            frame_protocol_version=1,
            name="laptop",
            runners=[_RUNNER_ID],
            capabilities=[CAP_SELF_UPDATE],
        ),
    )
    registry = app.state.host_registry
    await poll_until_async(lambda: registry.get(_HOST_ID) is not None, timeout_s=budget(5.0))
    await poll_until_async(lambda: announced.call_count == 1, timeout_s=budget(5.0))
    session = store.create_conversation(host_id=_HOST_ID, workspace="/ws", runner_id=_RUNNER_ID)
    store.set_session_live_status(session.id, "running")

    request = HostRequestUpdateFrame(runners=[_RUNNER_ID])
    with caplog.at_level(logging.DEBUG, logger="omnigent.server.app"):
        await _send(comm, request)
        await poll_until_async(lambda: "turn_running" in caplog.text, timeout_s=budget(5.0))
    assert registry.update_progress(_HOST_ID) is None

    # A check that fails is logged and leaves the tunnel open for the next one.
    with monkeypatch.context() as broken:
        broken.setattr(store, "list_conversations_by_runner_id", Mock(side_effect=RuntimeError))
        await _send(comm, request)
        await poll_until_async(
            lambda: f"Automatic update check failed for host {_HOST_ID}" in caplog.text,
            timeout_s=budget(5.0),
        )

    store.set_session_live_status(session.id, "idle")
    await _send(comm, request)

    assert (await _next_update(comm)).target == _TARGET
    progress = registry.update_progress(_HOST_ID)
    assert progress is not None and progress["state"] == "updating"
    # Open pages are told at once, so the banner shows the update.
    await poll_until_async(lambda: announced.call_count == 2, timeout_s=budget(5.0))
    await comm.send_input({"type": "websocket.disconnect", "code": 1000})
    await comm.wait(timeout=budget(5.0))
