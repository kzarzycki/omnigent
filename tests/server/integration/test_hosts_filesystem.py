"""
Integration tests for ``GET /v1/hosts/{id}/filesystem`` and
``GET /v1/hosts/{id}/filesystem/{path}``.

Wires up a real host tunnel + REST router pair, drives a fake host
that auto-replies to ``host.list_dir`` frames, and exercises the
endpoint's contract end-to-end. The REST shape mirrors the existing
session-scoped filesystem endpoint
(``GET /v1/sessions/{id}/resources/environments/default/filesystem``)
so the Web UI's existing tree component can be reused with a different
URL prefix.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any

import pytest
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from httpx import ASGITransport, AsyncClient

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_TEXT_FILE_RANGES,
    HostFsRequestFrame,
    HostFsResultFrame,
    HostHelloFrame,
    HostListDirFrame,
    HostListDirResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.routes.host_tunnel import create_host_tunnel_router
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.routes.skills import create_skills_router
from omnigent.server.single_flight import PollSingleFlightMiddleware
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.host_store import HostStore
from tests.server.helpers import websocket_scope as _websocket_scope

# Interim: any test using the ``fs_setup`` mock host tunnel can flake
# with a 409 "host is offline" under parallel CI load (mock-WS starved
# and deregistered). Module-wide because a worksteal change spread the
# flake beyond ``root_forwards_tilde``. Tests are
# sub-second; remove once the liveness race is fixed.
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.flaky(reruns=2, reruns_delay=1),
]

_HOST_ID = "9ab0645ef9c07bb922a404d4ec2466a9"
_HOST_NAME = "fs-test-laptop"


def _hello_text(name: str = _HOST_NAME, capabilities: list[str] | None = None) -> str:
    """Encode a hello frame for tests.

    :param name: Host name reported in the hello frame.
    :param capabilities: Capability tokens the fake host advertises, e.g.
        ``[CAP_TEXT_FILE_RANGES]``; none by default.
    :returns: JSON-encoded hello frame.
    """
    return encode_host_frame(
        HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name=name,
            capabilities=capabilities or [],
        )
    )


@pytest.fixture()
def fs_app(
    db_uri: str,
) -> tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore]:
    """
    App with host tunnel + REST routes for filesystem-browse tests.

    :param db_uri: SQLite URI fixture.
    :returns: (app, registry, host_store, conv_store).
    """
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_host_tunnel_router(registry, host_store),
        prefix="/v1",
    )
    app.include_router(
        create_hosts_router(registry, host_store, conv_store),
        prefix="/v1",
    )

    app.include_router(create_skills_router(registry, host_store, conv_store), prefix="/v1")

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(
        request: Request,
        exc: OmnigentError,
    ) -> JSONResponse:
        """Convert application errors to structured JSON responses."""
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return app, registry, host_store, conv_store


@pytest.fixture()
async def fs_setup(
    request: pytest.FixtureRequest,
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> AsyncIterator[
    tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ]
]:
    """
    Connect a mock host and start an auto-replier for list_dir frames.

    Tests register fake replies in ``replies`` (path → reply dict)
    before calling the REST endpoint. The auto-replier consumes
    frames the route layer pushes through the registry, decodes
    them, and resolves the matching pending future — mirroring
    what host_tunnel.py does in production.

    :param request: Indirect parametrization may pass the host's capability tokens.
    :param fs_app: The fixture above.
    :returns: Async iterator yielding the wired-up state.
    """
    app, registry, _hs, _cs = fs_app
    capabilities: list[str] = getattr(request, "param", [])
    path = f"/v1/hosts/{_HOST_ID}/tunnel"
    comm = ApplicationCommunicator(app, _websocket_scope(path))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=1.0)
    assert accepted["type"] == "websocket.accept"
    await comm.send_input(
        {"type": "websocket.receive", "text": _hello_text(capabilities=capabilities)}
    )
    while registry.get(_HOST_ID) is None:
        await asyncio.sleep(0.01)

    conn = registry.get(_HOST_ID)
    assert conn is not None
    replies: dict[str, dict[str, Any]] = {}
    requested_ops: list[tuple[str, str]] = []
    requested_params: list[dict[str, Any]] = []
    app.state.requested_fs_ops = requested_ops
    app.state.requested_fs_params = requested_params

    async def _drain() -> None:
        """Drain outbound WS frames from the communicator and reply.

        The route enqueues frames on ``conn.outbound_queue``; the
        host tunnel's ``_sender_loop`` then forwards them to the
        WebSocket as ``websocket.send`` events. We pop those
        events from the communicator's output queue, decode each
        list_dir frame, and feed the configured reply back as a
        ``websocket.receive`` event — which the route's receive
        loop turns into a resolved future.

        Runs until fixture teardown cancels the task.
        """
        while True:
            output = await comm.receive_output(timeout=None)
            if output.get("type") != "websocket.send":
                continue
            text = output.get("text")
            if not isinstance(text, str):
                continue
            frame = decode_host_frame(text)
            if isinstance(frame, HostSkillsFrame):
                reply = replies[f"skills:{frame.harness}:{frame.path}"]
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostSkillsResultFrame(
                                request_id=frame.request_id,
                                status=reply.get("status", "ok"),
                                skills=reply.get("skills", []),
                                error=reply.get("error"),
                                error_code=reply.get("error_code"),
                                warnings=reply.get("warnings", []),
                            )
                        ),
                    }
                )
                continue
            if isinstance(frame, HostModelOptionsFrame):
                reply = replies.get(f"model:{frame.harness}", {})
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostModelOptionsResultFrame(
                                request_id=frame.request_id,
                                status=reply.get("status", "ok"),
                                models=reply.get("models", []),
                                routable_models=reply.get("routable_models", []),
                                error=reply.get("error"),
                            )
                        ),
                    }
                )
                continue
            if isinstance(frame, HostFsRequestFrame):
                reply = replies[f"fs:{frame.workspace}"]
                requested_ops.append((frame.op, frame.workspace))
                requested_params.append(frame.params)
                await comm.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_host_frame(
                            HostFsResultFrame(request_id=frame.request_id, **reply)
                        ),
                    }
                )
                continue
            if not isinstance(frame, HostListDirFrame):
                continue
            reply = replies.get(frame.path)
            if reply is None:
                # Default reply: path missing. Tests must register
                # a reply for every path they expect to be queried.
                reply_frame = HostListDirResultFrame(
                    request_id=frame.request_id,
                    status="ok",
                    error="path does not exist",
                )
            else:
                reply_frame = HostListDirResultFrame(
                    request_id=frame.request_id,
                    status=reply.get("status", "ok"),
                    entries=reply.get("entries", []),
                    has_more=reply.get("has_more", False),
                    error=reply.get("error"),
                )
            await comm.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(reply_frame),
                }
            )

    drain_task = asyncio.create_task(_drain())
    try:
        yield app, registry, comm, replies, drain_task
    finally:
        drain_task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await drain_task
        finally:
            await comm.send_input({"type": "websocket.disconnect", "code": 1000})
            await comm.wait(timeout=5.0)


# ── Happy path ──────────────────────────────────────────


async def test_list_filesystem_survives_idle_mock_host(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An idle mock host stays connected until fixture teardown."""
    app, registry, comm, replies, _drain = fs_setup
    replies["~"] = {"entries": []}
    await asyncio.sleep(0.75)
    assert not comm.future.done()
    assert registry.get(_HOST_ID) is not None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem")
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "reply,status,expected",
    [
        (
            {"skills": [{"name": "toolkit:review", "description": "Review changes"}]},
            200,
            {
                "skills": [
                    {
                        "name": "toolkit:review",
                        "description": "Review changes",
                        "display_name": None,
                    }
                ],
                "warnings": [],
            },
        ),
        (
            {"skills": [{"name": "ste", "description": "STE", "display_name": "Simplified STE"}]},
            200,
            {
                "skills": [
                    {"name": "ste", "description": "STE", "display_name": "Simplified STE"}
                ],
                "warnings": [],
            },
        ),
        ({"skills": []}, 200, {"skills": [], "warnings": []}),
        (
            {
                "skills": [],
                "warnings": ["Codex plugin skills unavailable: `codex plugin list` exited 1"],
            },
            200,
            {
                "skills": [],
                "warnings": ["Codex plugin skills unavailable: `codex plugin list` exited 1"],
            },
        ),
        (
            {"status": "failed", "error_code": "not_directory", "error": "directory missing"},
            404,
            {"detail": "directory missing"},
        ),
        (
            {"status": "failed", "error_code": "invalid_path", "error": "invalid directory"},
            400,
            {"detail": "invalid directory"},
        ),
        (
            {"status": "failed", "error_code": "discovery_failed", "error": "discovery failed"},
            502,
            {"detail": "discovery failed"},
        ),
        (
            {"status": "failed", "error_code": "rate_limited", "error": "try again shortly"},
            503,
            {"detail": "try again shortly"},
        ),
    ],
)
async def test_host_skills_round_trip_without_session(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    reply: dict[str, Any],
    status: int,
    expected: dict[str, Any],
) -> None:
    app, registry, _comm, replies, _drain = fs_setup
    replies["skills:claude-sdk:~/project with spaces"] = reply
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude", "path": "~/project with spaces"},
        )
    assert response.status_code == status, response.text
    assert response.json() == expected
    conn = registry.get(_HOST_ID)
    assert conn is not None
    assert conn.pending_skills == {}


@pytest.mark.parametrize("params", [{}, {"path": ""}])
async def test_host_skills_requires_directory(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    params: dict[str, str],
) -> None:
    app, _registry, _host_store, _conv_store = fs_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude-native", **params},
        )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "host_state,status", [("missing", 404), ("offline", 409), ("other_replica", 400)]
)
async def test_host_skills_requires_connected_host(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    host_state: str,
    status: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.server.routes._host_launch._deployment_is_sharded", lambda: True)
    app, registry, host_store, _conv_store = fs_app
    if host_state != "missing":
        host_store.upsert_on_connect(_HOST_ID, "test-host", "local")
        if host_state == "offline":
            host_store.set_offline(_HOST_ID)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(
            "/v1/skills",
            params={"host_id": _HOST_ID, "harness": "claude-native", "path": "~"},
        )
    assert response.status_code == status, response.text
    assert registry.get(_HOST_ID) is None


@pytest.mark.parametrize("share_polls", [False, True])
async def test_host_model_options_returns_prelaunch_catalog(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    monkeypatch: pytest.MonkeyPatch,
    share_polls: bool,
) -> None:
    """The REST endpoint proxies the selected host's launch catalog."""
    app, registry, _comm, replies, _drain = fs_setup
    poll_app = PollSingleFlightMiddleware(app, enabled=share_polls)
    sent: list[str] = []
    send_text = registry.send_text

    # Count the transport work without replacing the route or the host round trip.
    def record_send(conn: HostConnection, data: str) -> None:
        if isinstance(decode_host_frame(data), HostModelOptionsFrame):
            sent.append(data)
        send_text(conn, data)

    monkeypatch.setattr(registry, "send_text", record_send)
    replies["model:claude-native"] = {
        "models": [
            {
                "id": "sonnet",
                "model": "system.ai.claude-sonnet-4-6[1m]",
                "displayName": "Sonnet 4.6",
            }
        ],
        "routable_models": ["system.ai.claude-sonnet-4-6[1m]"],
    }

    async with AsyncClient(
        transport=ASGITransport(app=poll_app), base_url="http://test"
    ) as client:
        path = f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options"
        responses = await asyncio.gather(*(client.get(path) for _ in range(20)))
        assert len(sent) == (1 if share_polls else 20)
        assert all(response.status_code == 200 for response in responses)
        assert all(response.json() == responses[0].json() for response in responses)
        # Sharing ends with the response; a later poll still asks the host.
        later = await client.get(path)
        assert later.status_code == 200
        assert later.json() == responses[0].json()
        assert len(sent) == (2 if share_polls else 21)

    assert responses[0].json() == {
        "models": [
            {
                "id": "sonnet",
                "model": "system.ai.claude-sonnet-4-6[1m]",
                "displayName": "Sonnet 4.6",
            }
        ],
        # The frame's routable set reaches the web client instead of being
        # dropped at the route boundary.
        "routable_models": ["system.ai.claude-sonnet-4-6[1m]"],
        # A healthy catalog has no reason to report.
        "error": None,
    }


async def test_host_model_options_hide_blocked_models_and_efforts(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new-session picker never lists a model or effort the server blocks."""
    from omnigent.server import model_block_list

    monkeypatch.setattr(
        model_block_list,
        "_current",
        model_block_list.parse_model_block_list(
            {"blocked_models": ["fixture-model-blocked"], "blocked_efforts": ["max"]}
        ),
    )
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:claude-native"] = {
        "models": [
            {"id": "blocked", "model": "fixture-model-blocked[1m]", "isDefault": True},
            {
                "id": "kept",
                "model": "fixture-model-kept",
                "defaultReasoningEffort": "max",
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "high"},
                    {"reasoningEffort": "max"},
                ],
            },
        ],
        "routable_models": ["fixture-model-blocked", "fixture-model-kept"],
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options")

    assert resp.status_code == 200
    assert resp.json()["models"] == [
        {
            "id": "kept",
            "model": "fixture-model-kept",
            "supportedReasoningEfforts": [{"reasoningEffort": "high"}],
        }
    ]
    assert resp.json()["routable_models"] == ["fixture-model-kept"]


async def test_host_model_options_probe_failure_returns_bad_gateway(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """A failed host probe is a structured non-OK HTTP response."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:codex-native"] = {
        "status": "failed",
        "error": "the codex model probe failed — see the host log",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex-native/model-options",
        )

    assert resp.status_code == 502
    assert resp.json() == {"detail": "the codex model probe failed — see the host log"}


async def test_host_model_options_reports_probe_error_without_500(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """An empty catalog carries the host's reason instead of failing the request.

    The host answers ``status="ok"`` with no models and an ``error`` string
    explaining why (a failed probe is not a transport failure, so it is not a
    502). The reason has to survive response serialization — a response model
    that does not declare ``error`` drops the explanation, and a route
    annotated ``dict[str, list[Any]]`` rejected the string outright as a 500.
    """
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:codex-native"] = {
        "status": "ok",
        "models": [],
        "routable_models": [],
        "error": "the codex model probe failed — see the host log",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/harnesses/codex-native/model-options",
        )

    assert resp.status_code == 200
    assert resp.json() == {
        "models": [],
        "routable_models": [],
        "error": "the codex model probe failed — see the host log",
    }


async def test_model_options_unsupported_harness_is_501(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """A harness with no host catalog is a permanent 501, not a retryable 502."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["model:acp"] = {
        "status": "unsupported",
        "error": "model options are unsupported for harness 'acp'",
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/harnesses/acp%3Aclaude-cloud/model-options")

    assert resp.status_code == 501
    assert "unsupported for harness" in resp.text


async def test_host_model_options_antigravity_native_catalog_and_refuses_unknown_model(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Antigravity returns a 200 catalog (not 501), and unknown --model is refused."""
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from omnigent.harnesses.antigravity_native import launch as agy_launch
    from omnigent.host.connect import HostProcess
    from omnigent.host.identity import HostIdentity

    app, registry, _hs, _cs = fs_app
    monkeypatch.setattr(agy_launch, "agy_binary_path", lambda: "/fake/bin/agy")
    real_run = agy_launch.subprocess.run

    def fake_run(argv: Any, *args: Any, **kwargs: Any) -> Any:
        # Only the agy catalog call is faked: the patch lands on the shared subprocess
        # module, so the omnigent-agents script's own git calls below must still reach git.
        if not (isinstance(argv, (list, tuple)) and argv and argv[0] == "/fake/bin/agy"):
            return real_run(argv, *args, **kwargs)
        return SimpleNamespace(
            returncode=0,
            stdout=(
                "gemini-4-neon-high\tGemini 4 Neon (High)\n"
                "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
            ),
        )

    monkeypatch.setattr(agy_launch.subprocess, "run", fake_run)

    host = HostProcess(
        identity=HostIdentity(host_id=_HOST_ID, name=_HOST_NAME),
        server_url="http://test",
    )
    comm = ApplicationCommunicator(app, _websocket_scope(f"/v1/hosts/{_HOST_ID}/tunnel"))
    await comm.send_input({"type": "websocket.connect"})
    accepted = await comm.receive_output(timeout=1.0)
    assert accepted["type"] == "websocket.accept"
    await comm.send_input({"type": "websocket.receive", "text": _hello_text()})
    while registry.get(_HOST_ID) is None:
        await asyncio.sleep(0.01)

    async def _dispatch_host_frames() -> None:
        while True:
            output = await comm.receive_output(timeout=None)
            if output.get("type") != "websocket.send":
                continue
            text = output.get("text")
            if not isinstance(text, str):
                continue
            frame = decode_host_frame(text)
            if isinstance(frame, HostModelOptionsFrame):
                reply = await host._handle_model_options(frame)
                await comm.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(reply)}
                )

    drain = asyncio.create_task(_dispatch_host_frames())
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get(
                f"/v1/hosts/{_HOST_ID}/harnesses/antigravity-native/model-options"
            )
    finally:
        drain.cancel()
        with suppress(asyncio.CancelledError):
            await drain
        await comm.send_input({"type": "websocket.disconnect", "code": 1000})
        await comm.wait(timeout=1.0)

    assert resp.status_code == 200
    payload = resp.json()
    assert payload == {
        "models": [
            {
                "id": "gemini-4-neon",
                "model": "gemini-4-neon",
                "displayName": "Gemini 4 Neon",
                "isDefault": True,
                "supportedReasoningEfforts": [
                    {"reasoningEffort": "medium"},
                    {"reasoningEffort": "high"},
                ],
                "defaultReasoningEffort": "high",
                "aliases": ["gemini-4-neon-high", "gemini-4-neon-medium"],
            },
        ],
        "routable_models": ["gemini-4-neon", "gemini-4-neon-high", "gemini-4-neon-medium"],
        "error": None,
    }

    # Verify the same start-time check other harnesses use now refuses an unknown agy model.
    script_path = (
        Path(__file__).resolve().parents[3]
        / ".claude"
        / "skills"
        / "omnigent-agents"
        / "scripts"
        / "omnigent_agent.py"
    )
    spec = importlib.util.spec_from_file_location("_test_omnigent_agent_agy", script_path)
    assert spec is not None and spec.loader is not None
    omnigent_agent = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = omnigent_agent
    spec.loader.exec_module(omnigent_agent)
    # Which harnesses may start depends on the machine's loop config and login, not on this test.
    monkeypatch.setattr(omnigent_agent, "harness_refusal", lambda *_args: "")
    # A start waits while the host is over capacity, so a busy test machine would hang here.
    monkeypatch.setattr(omnigent_agent, "wait_for_room", lambda *_args: None)

    created: list[tuple[str, str | None]] = []
    sent: list[str] = []

    class _RouteBackedOmnigent(omnigent_agent.Omnigent):
        def __init__(self) -> None:
            self.host_id = _HOST_ID
            self.base = "http://test"
            self.headers: dict[str, str] = {}

        def harness(self, name: str) -> str:
            assert name == "antigravity-native-ui"
            return "antigravity-native"

        def hosts(self) -> dict[str, str]:
            return {_HOST_ID: _HOST_NAME}

        def call(self, method: str, path: str, body: object = None) -> dict[str, Any]:
            if (method, path) == ("GET", "/v1/hosts"):
                # The agy start's orchestration-host check: this host offers no `orchestration`.
                return {"hosts": [{"host_id": _HOST_ID, "name": _HOST_NAME, "capabilities": []}]}
            assert (method, path) == (
                "GET",
                f"/v1/hosts/{_HOST_ID}/harnesses/antigravity-native/model-options",
            )
            return payload

        def create(
            self,
            agent: str,
            title: str,
            model: str | None = None,
            *_rest: object,
        ) -> str:
            created.append((agent, model))
            return "sess_agy_1"

        def send(self, _sid: str, message: str) -> None:
            sent.append(message)

        def items(self, _sid: str, *_args: object, **_kwargs: object) -> list[dict[str, Any]]:
            return [{"type": "user_message", "text": sent[-1]}] if sent else []

        def info(self, _sid: str) -> dict[str, Any]:
            return {"model": created[-1][1], "reasoning_effort": None}

    og = _RouteBackedOmnigent()
    with pytest.raises(omnigent_agent.Fail, match=r"lists no such model.*gemini-4-neon-high"):
        omnigent_agent.start(
            og,
            "antigravity-native-ui",
            "t",
            "do X",
            tmp_path / "r.md",
            None,
            0,
            model="no-such-agy-model",
        )
    assert created == []

    omnigent_agent.start(
        og,
        "antigravity-native-ui",
        "t",
        "do X",
        tmp_path / "r.md",
        None,
        0,
        model="gemini-4-neon-medium",
    )
    assert created == [("antigravity-native-ui", "gemini-4-neon-medium")]


async def test_list_filesystem_returns_paginated_entries(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify the endpoint returns the runner-compatible response shape:
    ``{"object": "list", "data": [...], "has_more": bool}``.

    Without this match, the Web UI's existing
    ``fetchWorkspaceDirectory`` hook would fail to parse the
    response (different field names) and the picker would render
    no entries.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["/Users/corey/projects"] = {
        "entries": [
            HostListDirEntry(
                name="src",
                path="/Users/corey/projects/src",
                type="directory",
                bytes=None,
                modified_at=1779980000,
            ),
            HostListDirEntry(
                name="README.md",
                path="/Users/corey/projects/README.md",
                type="file",
                bytes=42,
                modified_at=1779980100,
            ),
        ],
        "has_more": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/projects")
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["object"] == "list"
    assert payload["has_more"] is False
    names = [entry["name"] for entry in payload["data"]]
    assert names == ["src", "README.md"]
    # Type field present and correct so the Web UI can pick the
    # right icon.
    types = [entry["type"] for entry in payload["data"]]
    assert types == ["directory", "file"]


async def test_list_filesystem_root_forwards_tilde(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that the empty-path endpoint forwards ``~`` to the host.

    Per ``designs/SESSION_WORKSPACE_SELECTION.md``: the host is the
    source of truth for ``~``; the server passes tildes through
    unchanged. The fixture's reply table is keyed by the path the
    server sent, so a ``~`` key matching a successful response
    proves the forward.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["~"] = {
        "entries": [
            HostListDirEntry(
                name="projects",
                path="/Users/corey/projects",
                type="directory",
                bytes=None,
                modified_at=1779980200,
            ),
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # No trailing path → server forwards ~.
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["name"] == "projects"


async def test_list_filesystem_tilde_path_forwards_unchanged(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that ``~/projects`` in the URL reaches the host as
    ``~/projects`` (not URL-decoded into something else, not
    server-expanded).

    Pairs with the previous test to fully pin the tilde-forwarding
    contract — covering both the empty-path-defaults-to-~ case
    and the explicit-tilde-in-path case.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["~/projects"] = {
        "entries": [
            HostListDirEntry(
                name="myapp",
                path="/Users/corey/projects/myapp",
                type="directory",
                bytes=None,
                modified_at=1779980300,
            ),
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/~/projects")
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"][0]["name"] == "myapp"


# ── Error paths ─────────────────────────────────────────


async def test_list_filesystem_unknown_host_returns_404(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a request for a host that doesn't exist returns 404.

    The route must look the host up in the host_store first; an
    unauthenticated probe for a non-existent host shouldn't reveal
    other hosts' existence either.
    """
    app, _reg, _hs, _cs = fs_app
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/7139b7e896ef9478abca6480107d1677/filesystem")
    assert resp.status_code == 404


async def test_list_filesystem_offline_host_returns_409(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify a request for an offline host returns 409.

    The host record exists in the DB but is offline and not in the registry
    — list_dir requires a live tunnel so the only sensible
    response is "host is offline" (409 Conflict, mirroring the
    launch endpoint).
    """
    app, _reg, host_store, _cs = fs_app
    # Persist the host record as offline and never register a tunnel.
    host_store.upsert_on_connect(
        host_id="3d9665477127e41f42de3f4109418173",
        name="offline-host",
        user_id="local",
    )
    host_store.set_offline("3d9665477127e41f42de3f4109418173")  # pragma: allowlist secret
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/v1/hosts/3d9665477127e41f42de3f4109418173/filesystem")
    assert resp.status_code == 409


async def test_list_filesystem_missing_path_returns_404(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify that browsing a non-existent path on the host returns 404.

    The host returns ``status: "ok", error: "path does not exist"``;
    the route must distinguish that from a successful empty
    listing and surface it as 404 so the Web UI can render a
    "not found" state.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    # No reply registered for this path → fixture returns the
    # default "path does not exist" reply.
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/missing")
    assert resp.status_code == 404
    assert "path does not exist" in resp.text


async def test_list_filesystem_host_io_failure_returns_502(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify ``status: "failed"`` from the host surfaces as 502.

    Distinguishes legitimate "missing path" (404) from
    server-side I/O errors (502 Bad Gateway). Without this, the
    Web UI couldn't tell whether to retry or surface a permanent
    error.
    """
    app, _reg, _comm, replies, _drain = fs_setup
    replies["/Users/corey/io_fail"] = {
        "status": "failed",
        "error": "scandir failed: I/O error",
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/Users/corey/io_fail")
    assert resp.status_code == 502


async def test_list_filesystem_nul_byte_in_path_returns_400(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify NUL byte in path is rejected with 400 before reaching
    the host.

    A NUL byte would never make it through ``os.scandir`` cleanly
    on the host, but rejecting it at the route layer is cheaper
    and surfaces a clearer error than a generic OSError.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/foo%00bar")
    assert resp.status_code == 400


# ── Auth / multi-user ───────────────────────────────────


async def test_list_filesystem_owner_check_blocks_other_users(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """
    Verify the owner check returns 403 when an authenticated caller
    is not the host owner.

    ``designs/SESSION_WORKSPACE_SELECTION.md`` "Security surface":
    the endpoint exposes the entire host filesystem to the host
    owner, and v1 deliberately does not extend it to non-owner
    users. This test pins that contract: a host owned by alice,
    accessed with bob's identity → 403.
    """
    from omnigent.server.auth import AuthProvider

    _app, _reg, host_store, conv_store = fs_app
    # Re-mount routes with an auth provider that returns the
    # X-Test-User header. Mirrors the pattern in test_hosts_api.py.

    class _Stub(AuthProvider):
        """Stub auth provider that reads X-Test-User from request.

        :returns: User id from the header, or ``None``.
        """

        def get_user_id(self, request: Any) -> str | None:
            """Extract user id from the X-Test-User header.

            :param request: FastAPI Request or WebSocket.
            :returns: Header value or ``None``.
            """
            return request.headers.get("X-Test-User")

    auth = _Stub()
    auth_app = FastAPI()
    registry = HostRegistry()
    auth_app.include_router(
        create_host_tunnel_router(registry, host_store, auth_provider=auth),
        prefix="/v1",
    )
    auth_app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
        ),
        prefix="/v1",
    )

    # Persist a host owned by alice.
    host_store.upsert_on_connect(
        host_id="f54bb9272002938a3a934bfcb6bb228a",
        name="alice-laptop",
        user_id="alice@example.com",
    )

    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        resp = await client.get(
            "/v1/hosts/f54bb9272002938a3a934bfcb6bb228a/filesystem",
            headers={"X-Test-User": "bob@example.com"},
        )
    assert resp.status_code == 403


# ── GET /v1/hosts/{id}/files/{path} ─────────────────────

_FsSetup = tuple[
    FastAPI,
    HostRegistry,
    ApplicationCommunicator,
    dict[str, dict[str, Any]],
    asyncio.Task[None],
]


async def _get_host_file(
    app: FastAPI, path: str, host_id: str = _HOST_ID, params: dict[str, Any] | None = None
) -> Any:
    """GET the host file route for ``path`` (as written in the URL) with query ``params``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get(f"/v1/hosts/{host_id}/files/{path}", params=params)


async def test_read_host_file_returns_text_without_a_session(fs_setup: _FsSetup) -> None:
    """A text file on a host with no session comes back in the fixed shape."""
    app, _reg, _comm, replies, _drain = fs_setup
    path = "/work/proj/.claude/settings.local.json"
    content = '{"remote": {"defaultEnvironmentId": "env_example"}}'
    replies[f"fs:{path}"] = {
        "status": "ok",
        "payload": {"object": "file", "path": path, "size": len(content), "content": content},
    }

    resp = await _get_host_file(app, "work/proj/.claude/settings.local.json")

    assert resp.status_code == 200
    assert resp.json() == {
        "object": "file",
        "path": path,
        "size": len(content),
        "content": content,
    }
    assert app.state.requested_fs_ops == [("read_text_file", path)]


async def test_read_host_file_forwards_tilde_path(fs_setup: _FsSetup) -> None:
    """A ``~`` path reaches the host unchanged so the host expands it."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["fs:~/note.txt"] = {
        "status": "ok",
        "payload": {"object": "file", "path": "/home/u/note.txt", "size": 2, "content": "hi"},
    }

    resp = await _get_host_file(app, "~/note.txt")

    assert resp.status_code == 200
    assert resp.json()["path"] == "/home/u/note.txt"


@pytest.mark.parametrize(
    "status,code,detail",
    [
        (404, "not_found", "file does not exist"),
        (400, "is_a_directory", "path is a directory; use /filesystem to list it"),
        (400, "not_utf8", "file is not valid UTF-8"),
        (413, "too_large", "file is larger than 65536 bytes"),
        (403, "forbidden_path", "credential files cannot be read"),
    ],
)
async def test_read_host_file_maps_host_errors(
    fs_setup: _FsSetup, status: int, code: str, detail: str
) -> None:
    """Missing, directory, non-UTF-8, oversized and refused paths keep the host's status."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["fs:/work/x"] = {
        "status": "error",
        "error_status": status,
        "error_code": code,
        "error": detail,
    }

    resp = await _get_host_file(app, "work/x")

    assert resp.status_code == status
    assert detail in resp.text


@pytest.mark.parametrize("fs_setup", [[CAP_TEXT_FILE_RANGES]], indirect=True)
@pytest.mark.parametrize(
    "query,forwarded",
    [
        ({"offset": "65535"}, {"offset": 65535, "limit": 65536}),
        ({"limit": "100"}, {"offset": 0, "limit": 100}),
        ({"offset": "0", "limit": "1000000"}, {"offset": 0, "limit": 65536}),
    ],
)
async def test_read_host_file_forwards_a_range_and_its_fields(
    fs_setup: _FsSetup, query: dict[str, str], forwarded: dict[str, int]
) -> None:
    """Range parameters reach the frame (limit cut to 64 KiB) and range fields pass through."""
    app, _reg, _comm, replies, _drain = fs_setup
    payload = {
        "object": "file",
        "path": "/work/big.md",
        "size": 204800,
        "offset": forwarded["offset"],
        "length": 10,
        "next_offset": forwarded["offset"] + 10,
        "mtime_ns": 1763900000000000000,
        "content": "0123456789",
    }
    replies["fs:/work/big.md"] = {"status": "ok", "payload": payload}

    resp = await _get_host_file(app, "work/big.md", params=query)

    assert resp.status_code == 200
    assert resp.json() == payload
    assert app.state.requested_fs_params == [forwarded]


async def test_read_host_file_without_a_range_forwards_no_params(fs_setup: _FsSetup) -> None:
    """A request with no range keeps today's frame, even on a host that predates ranges."""
    app, _reg, _comm, replies, _drain = fs_setup
    replies["fs:/work/x"] = {
        "status": "ok",
        "payload": {"object": "file", "path": "/work/x", "size": 2, "content": "hi"},
    }

    resp = await _get_host_file(app, "work/x")

    assert resp.status_code == 200
    assert app.state.requested_fs_params == [{}]


@pytest.mark.parametrize("fs_setup", [[CAP_TEXT_FILE_RANGES]], indirect=True)
@pytest.mark.parametrize(
    "query", [{"offset": "-1"}, {"limit": "0"}, {"offset": "0", "limit": "-3"}]
)
async def test_read_host_file_invalid_range_is_400_before_asking_the_host(
    fs_setup: _FsSetup, query: dict[str, str]
) -> None:
    """A negative offset or a limit below 1 is a 400 ``invalid_range``; the host is not asked."""
    app, _reg, _comm, _replies, _drain = fs_setup

    resp = await _get_host_file(app, "work/big.md", params=query)

    assert resp.status_code == 400
    assert "invalid_range" in resp.text
    assert app.state.requested_fs_ops == []


async def test_read_host_file_range_on_a_host_without_ranges_is_409(fs_setup: _FsSetup) -> None:
    """A host that does not advertise ``text_file_ranges`` is a 409 and is never asked."""
    app, _reg, _comm, _replies, _drain = fs_setup

    resp = await _get_host_file(app, "work/big.md", params={"offset": "65535"})

    assert resp.status_code == 409
    assert "host_upgrade_required" in resp.text
    assert app.state.requested_fs_ops == []


@pytest.mark.parametrize("fs_setup", [[CAP_TEXT_FILE_RANGES]], indirect=True)
@pytest.mark.parametrize("query", [{}, {"offset": "0", "limit": "10"}])
@pytest.mark.parametrize(
    "path",
    ["work/.credentials.json", "work/auth.json", "work/.env", "work/.env.local", "~/.ssh/id_rsa"],
)
async def test_read_host_file_refuses_credential_paths_before_asking_the_host(
    fs_setup: _FsSetup, path: str, query: dict[str, str]
) -> None:
    """A deny-listed path is a 403 and never reaches the host, ranged or not."""
    app, _reg, _comm, _replies, _drain = fs_setup

    resp = await _get_host_file(app, path, params=query)

    assert resp.status_code == 403
    assert app.state.requested_fs_ops == []


async def test_read_host_file_offline_host_returns_503(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """A host record with no live tunnel answers 503."""
    app, _reg, host_store, _cs = fs_app
    host_store.upsert_on_connect(host_id=_HOST_ID, name="offline-host", user_id="local")
    host_store.set_offline(_HOST_ID)

    resp = await _get_host_file(app, "work/x")

    assert resp.status_code == 503


async def test_read_host_file_unknown_host_returns_404(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
) -> None:
    """An unknown host id is a 404."""
    app, _reg, _hs, _cs = fs_app

    resp = await _get_host_file(app, "work/x", host_id="7139b7e896ef9478abca6480107d1677")

    assert resp.status_code == 404


@pytest.mark.parametrize("query", [{}, {"offset": "0", "limit": "10"}])
async def test_read_host_file_non_owner_returns_403(
    fs_app: tuple[FastAPI, HostRegistry, HostStore, SqlAlchemyConversationStore],
    query: dict[str, str],
) -> None:
    """Only the host owner can read: another user gets 403 and the host is never asked."""
    from omnigent.server.auth import AuthProvider

    _app, _reg, host_store, conv_store = fs_app

    class _Stub(AuthProvider):
        """Reads the caller id from the X-Test-User header."""

        def get_user_id(self, request: Any) -> str | None:
            """Return the header value or ``None``."""
            return request.headers.get("X-Test-User")

    auth = _Stub()
    auth_app = FastAPI()
    auth_app.include_router(
        create_hosts_router(HostRegistry(), host_store, conv_store, auth_provider=auth),
        prefix="/v1",
    )
    host_store.upsert_on_connect(
        host_id=_HOST_ID, name="alice-laptop", user_id="alice@example.com"
    )

    async with AsyncClient(
        transport=ASGITransport(app=auth_app), base_url="http://test"
    ) as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/files/work/x",
            headers={"X-Test-User": "bob@example.com"},
            params=query,
        )

    assert resp.status_code == 403


# ── Pagination ──────────────────────────────────────────


async def test_list_filesystem_forwards_pagination_params(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify the ``limit`` / ``after`` / ``before`` query params are
    forwarded to the host.list_dir frame.

    Capture the frame the route sent and assert its pagination
    fields match the request. Without this forwarding, the Web
    UI's "next page" / "prev page" buttons would silently always
    return the first page.
    """
    from omnigent.host.frames import HostListDirEntry

    app, registry, _comm, replies, _drain = fs_setup

    # Capture the most recent list_dir frame at the registry
    # level so the assertion sees the actual server output.
    captured: dict[str, Any] = {}
    original_send = registry.send_text

    def _capturing_send(conn: Any, text: str) -> None:
        """Wrap send_text to capture list_dir frames.

        :param conn: Host connection.
        :param text: Outbound JSON frame text.
        """
        frame = decode_host_frame(text)
        if isinstance(frame, HostListDirFrame):
            captured["limit"] = frame.limit
            captured["after"] = frame.after
            captured["before"] = frame.before
        original_send(conn, text)

    registry.send_text = _capturing_send  # type: ignore[method-assign]
    replies["/foo"] = {
        "entries": [
            HostListDirEntry(
                name="x",
                path="/foo/x",
                type="file",
                bytes=1,
                modified_at=1,
            ),
        ],
        "has_more": False,
    }

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/filesystem/foo",
            params={"limit": 5, "after": "/foo/m"},
        )
    assert resp.status_code == 200
    assert captured == {"limit": 5, "after": "/foo/m", "before": None}


async def test_list_filesystem_limit_above_max_rejected(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """
    Verify ``limit`` above the configured max is rejected with 422.

    Without an upper bound, a client could request a page of
    millions of entries — the host would happily attempt the
    listing and the JSON response could exhaust memory.
    """
    app, _reg, _comm, _replies, _drain = fs_setup
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(
            f"/v1/hosts/{_HOST_ID}/filesystem",
            params={"limit": 100_000},
        )
    # FastAPI returns 422 for failed Query validation.
    assert resp.status_code == 422


async def test_list_filesystem_windows_drive_path_is_not_posixified(
    fs_setup: tuple[
        FastAPI,
        HostRegistry,
        ApplicationCommunicator,
        dict[str, dict[str, Any]],
        asyncio.Task[None],
    ],
) -> None:
    """Windows drive paths must reach the host without a leading slash.

    FastAPI strips the URL leading slash; the handler used to always
    prepend ``/``, turning ``C:/Users/me/work`` into ``/C:/Users/me/work``
    which does not exist. The picker then fell through to the drive root.
    """
    from omnigent.host.frames import HostListDirEntry

    app, _reg, _comm, replies, _drain = fs_setup
    replies["C:/Users/alice/work"] = {
        "entries": [
            HostListDirEntry(
                name="src",
                path=r"C:\Users\alice\work\src",
                type="directory",
                bytes=None,
                modified_at=1779980000,
            ),
        ],
        "has_more": False,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/v1/hosts/{_HOST_ID}/filesystem/C:/Users/alice/work")
    assert resp.status_code == 200, resp.text
    names = [entry["name"] for entry in resp.json()["data"]]
    assert names == ["src"]
