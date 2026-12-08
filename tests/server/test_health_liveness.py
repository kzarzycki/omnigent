"""Tests for /health liveness caching and pure ASGI _ServerMetricsMiddleware."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import event

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.performance_metrics import RequestDurationAccessFormatter
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore


def _build_health_app(tmp_path: Path) -> tuple[FastAPI, SqlAlchemyConversationStore, str]:
    db_uri = f"sqlite:///{tmp_path / 'health.db'}"
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    agent = agent_store.create(
        agent_id=uuid.uuid4().hex,
        name="health-agent",
        bundle_location="unused",
    )
    conv = conv_store.create_conversation(agent_id=agent.id, title="health-session")
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
    )
    return app, conv_store, conv.id


@pytest.mark.asyncio
async def test_health_bare_and_session_ids_cache_hit_and_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "5")
    app, conv_store, session_id = _build_health_app(tmp_path)

    sql_statements: list[str] = []

    def _on_sql(_conn: object, _cur: object, stmt: str, *_rest: object) -> None:
        sql_statements.append(stmt)

    event.listen(conv_store._engine, "before_cursor_execute", _on_sql)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # Bare /health returns pre-encoded OK payload with zero SQL.
            sql_statements.clear()
            bare = await client.get("/health")
            assert bare.status_code == 200
            assert bare.json() == {"status": "ok"}
            assert bare.headers.get("x-request-id")
            assert sql_statements == []

            # First /health?session_ids=... populates the connectivity cache.
            first = await client.get("/health", params={"session_ids": session_id})
            assert first.status_code == 200
            first_body = first.json()
            assert first_body["status"] == "ok"
            assert first_body["sessions"][session_id]["runner_online"] is True

            # Label and live_status updates must NOT invalidate connectivity cache.
            conv_store.set_labels(session_id, {"status.line": "working"})
            conv_store.set_session_live_status(session_id, "running")

            # Warm /health?session_ids=... must execute zero SQL and zero to_thread hops.
            sql_statements.clear()
            to_thread_calls = 0
            real_to_thread = asyncio.to_thread

            async def _counting_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal to_thread_calls
                to_thread_calls += 1
                return await real_to_thread(func, *args, **kwargs)

            monkeypatch.setattr(asyncio, "to_thread", _counting_to_thread)
            warm = await client.get("/health", params={"session_ids": session_id})
            assert warm.status_code == 200
            assert warm.json() == first_body
            assert sql_statements == []
            assert to_thread_calls == 0

            # Binding a runner invalidates connectivity cache so liveness turns offline.
            monkeypatch.setattr(asyncio, "to_thread", real_to_thread)
            conv_store.replace_runner_id(session_id, "runner-offline")
            after_bind = await client.get("/health", params={"session_ids": session_id})
            assert after_bind.status_code == 200
            assert after_bind.json()["sessions"][session_id]["runner_online"] is False
    finally:
        event.remove(conv_store._engine, "before_cursor_execute", _on_sql)


@pytest.mark.asyncio
async def test_server_metrics_middleware_access_log_duration_and_request_id(
    tmp_path: Path,
) -> None:
    app, _, _ = _build_health_app(tmp_path)

    class _LogCapture(logging.Handler):
        def __init__(self) -> None:
            super().__init__()
            self.lines: list[str] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.lines.append(self.format(record))

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])

    capture = _LogCapture()
    capture.setFormatter(RequestDurationAccessFormatter("%(message)s"))
    access_logger = logging.getLogger("uvicorn.access")
    prev_handlers = list(access_logger.handlers)
    access_logger.handlers = [capture]
    prev_level = access_logger.level
    prev_propagate = access_logger.propagate
    access_logger.setLevel(logging.INFO)
    access_logger.propagate = False
    try:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host="127.0.0.1",
                port=port,
                log_config=None,
                access_log=True,
                lifespan="off",
            )
        )
        serve_task = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.02)
        try:
            async with httpx.AsyncClient() as client:
                r1 = await client.get(f"http://127.0.0.1:{port}/health")
                r2 = await client.get(
                    f"http://127.0.0.1:{port}/v1/nonexistent-route",
                    headers={"X-Request-Id": "client-rid-123"},
                )
        finally:
            server.should_exit = True
            await serve_task

        assert r1.status_code == 200
        assert r1.headers.get("x-request-id")
        assert r2.status_code == 404
        assert r2.headers.get("x-request-id")
        assert len(capture.lines) >= 2
        assert all(re.search(r'" \d{3} \d+\.\dms rid=', line) for line in capture.lines), (
            capture.lines
        )
    finally:
        access_logger.handlers = prev_handlers
        access_logger.setLevel(prev_level)
        access_logger.propagate = prev_propagate


@pytest.mark.asyncio
async def test_server_metrics_middleware_sse_ttfb_cancel_499_and_headers(
    tmp_path: Path,
) -> None:
    app, _, _ = _build_health_app(tmp_path)
    recorded_metrics: list[dict[str, Any]] = []
    orig_record = app.state.server_metrics_otel.record_request_duration

    def _capture_metric(**kwargs: Any) -> Any:
        recorded_metrics.append(kwargs)
        return orig_record(**kwargs)

    app.state.server_metrics_otel.record_request_duration = _capture_metric

    @app.get("/v1/_test_sse")
    async def _sse() -> StreamingResponse:
        async def _gen():
            for idx in range(3):
                yield f"data: {idx}\n\n".encode()
                await asyncio.sleep(0.15)

        return StreamingResponse(_gen(), media_type="text/event-stream")

    @app.get("/v1/_test_cancel")
    async def _cancel() -> dict[str, str]:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        fut.cancel()
        await fut
        return {"ok": "never"}

    @app.get("/v1/_test_echo_rid")
    async def _echo_rid() -> JSONResponse:
        return JSONResponse({"ok": True}, headers={"X-Request-Id": "handler-rid"})

    # Put test routes ahead of any catch-all mount.
    for _ in range(3):
        app.router.routes.insert(0, app.router.routes.pop())

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        t0 = time.monotonic()
        async with client.stream("GET", "/v1/_test_sse") as resp:
            body = b"".join([chunk async for chunk in resp.aiter_bytes()])
            assert body == b"data: 0\n\ndata: 1\n\ndata: 2\n\n"
            assert resp.headers.get("x-request-id")
        stream_wall_s = time.monotonic() - t0
        assert stream_wall_s >= 0.35

        cancel_resp = await client.get("/v1/_test_cancel")
        assert cancel_resp.status_code == 499
        assert cancel_resp.headers.get("x-request-id")

        echo_resp = await client.get(
            "/v1/_test_echo_rid",
            headers={"X-Request-Id": "client-rid"},
        )
        assert echo_resp.status_code == 200
        # Middleware overwrites handler-set X-Request-Id with a single canonical value.
        assert len(echo_resp.headers.get_list("x-request-id")) == 1
        assert echo_resp.headers.get("x-request-id") != "handler-rid"

    sse_metrics = [m for m in recorded_metrics if m["route"] == "/v1/_test_sse"]
    assert len(sse_metrics) == 1
    # SSE duration metric must reflect TTFB (response start), not full stream lifetime.
    assert sse_metrics[0]["duration_seconds"] < 0.25
    cancel_metrics = [m for m in recorded_metrics if m["route"] == "/v1/_test_cancel"]
    assert len(cancel_metrics) == 1
    assert cancel_metrics[0]["status_code"] == 499


@pytest.mark.asyncio
async def test_list_sessions_incremental_patch_after_non_structural_label_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "5")
    app, conv_store, session_id = _build_health_app(tmp_path)

    sql_statements: list[str] = []

    def _on_sql(conn: Any, cursor: Any, stmt: Any, params: Any, ctx: Any, many: Any) -> None:
        sql_statements.append(str(stmt))

    event.listen(conv_store._engine, "before_cursor_execute", _on_sql)
    if conv_store._conv_engine is not conv_store._engine:
        event.listen(conv_store._conv_engine, "before_cursor_execute", _on_sql)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            # Cold prime populates list_page_cache.
            r0 = await client.get("/v1/sessions")
            assert r0.status_code == 200
            row0 = next(item for item in r0.json()["data"] if item["id"] == session_id)
            assert row0["title"] == "health-session"

            # Non-structural label update (status.line) is patched in memory with 0 SQL.
            p1 = await client.patch(
                f"/v1/sessions/{session_id}",
                json={"labels": {"status.line": "working-now"}},
            )
            assert p1.status_code == 200

            sql_statements.clear()
            r1 = await client.get("/v1/sessions")
            assert r1.status_code == 200
            assert sql_statements == []
            row = next(item for item in r1.json()["data"] if item["id"] == session_id)
            assert row["labels"].get("status.line") == "working-now"

            # Structural update (title) bumps structural generation and re-queries SQL.
            p2 = await client.patch(f"/v1/sessions/{session_id}", json={"title": "Renamed Title"})
            assert p2.status_code == 200

            sql_statements.clear()
            r2 = await client.get("/v1/sessions")
            assert r2.status_code == 200
            assert len(sql_statements) > 0
            row2 = next(item for item in r2.json()["data"] if item["id"] == session_id)
            assert row2["title"] == "Renamed Title"
    finally:
        event.remove(conv_store._engine, "before_cursor_execute", _on_sql)
        if conv_store._conv_engine is not conv_store._engine:
            event.remove(conv_store._conv_engine, "before_cursor_execute", _on_sql)
