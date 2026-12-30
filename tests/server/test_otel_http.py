"""The ``omnigent.server.http`` span middleware."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.runtime import telemetry
from omnigent.server.app import BasePathMiddleware, SessionIdPathMiddleware
from omnigent.server.otel_http import ServerHttpSpanMiddleware

_SESSION = "conv_" + "a" * 32


@pytest.fixture
def exporter(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    memory = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(memory))
    monkeypatch.setattr(trace, "_TRACER_PROVIDER", provider)
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
    yield memory


class _Reject:
    """An outer middleware that answers before routing, as authentication does."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (b"x-reject", b"1") in scope.get("headers", []):
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await self.app(scope, receive, send)


def _app(tmp_path: Path) -> FastAPI:
    app = FastAPI()

    @app.get("/v1/sessions/{session_id}")
    async def session(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @app.post("/v1/agents")
    async def agents() -> None:
        raise HTTPException(503)

    @app.get("/v1/boom")
    async def boom() -> None:
        raise RuntimeError("boom")

    @app.get("/health")
    async def health() -> None:
        return None

    @app.get("/metrics")
    async def metrics() -> None:
        return None

    @app.websocket("/v1/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    (tmp_path / "app.js").write_text("")
    app.mount("/", StaticFiles(directory=tmp_path), name="web-ui")
    # The order create_app registers them in: the last one added is outermost.
    app.add_middleware(_Reject)
    app.add_middleware(SessionIdPathMiddleware)
    app.add_middleware(ServerHttpSpanMiddleware)
    app.add_middleware(BasePathMiddleware, base_path="/base")
    return app


def _spans(exporter: InMemorySpanExporter) -> list[ReadableSpan]:
    """The middleware's own spans; FastAPI can add spans of its own."""
    return [span for span in exporter.get_finished_spans() if span.name == "omnigent.server.http"]


def _attributes(exporter: InMemorySpanExporter) -> dict[str, object]:
    (span,) = _spans(exporter)
    return dict(span.attributes or {})


@pytest.mark.parametrize("prefix", ["", "/base"])
def test_span_uses_the_route_template(
    exporter: InMemorySpanExporter, tmp_path: Path, prefix: str
) -> None:
    TestClient(_app(tmp_path)).get(f"{prefix}/v1/sessions/{_SESSION}")

    assert _attributes(exporter) == {
        "http.method": "GET",
        "http.route": "/v1/sessions/{session_id}",
        "http.status_code": 200,
        "omnigent.session.id": _SESSION,
    }


@pytest.mark.parametrize(
    ("method", "path", "headers", "route", "status"),
    [
        ("GET", f"/v1/sessions/{_SESSION}", {"x-reject": "1"}, "/v1/sessions/{session_id}", 401),
        ("GET", "/v1/nope", {}, "<unmatched>", 404),
        ("POST", "/v1/agents", {}, "/v1/agents", 503),
        ("GET", "/v1/boom", {}, "/v1/boom", 500),
    ],
)
def test_failed_requests_are_recorded(
    exporter: InMemorySpanExporter,
    tmp_path: Path,
    method: str,
    path: str,
    headers: dict[str, str],
    route: str,
    status: int,
) -> None:
    client = TestClient(_app(tmp_path), raise_server_exceptions=False)

    assert client.request(method, path, headers=headers).status_code == status

    attributes = _attributes(exporter)
    assert (attributes["http.route"], attributes["http.status_code"]) == (route, status)
    (span,) = _spans(exporter)
    assert (span.status.status_code is StatusCode.ERROR) == (status >= 500)


def test_an_unhandled_exception_propagates(exporter: InMemorySpanExporter, tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="boom"):
        TestClient(_app(tmp_path)).get("/v1/boom")

    (span,) = _spans(exporter)
    assert [event.name for event in span.events] == ["exception"]


@pytest.mark.parametrize("prefix", ["", "/base"])
@pytest.mark.parametrize("path", ["/health", "/metrics", "/app.js", "/c/abc"])
def test_probes_and_static_files_are_skipped(
    exporter: InMemorySpanExporter, tmp_path: Path, prefix: str, path: str
) -> None:
    TestClient(_app(tmp_path)).get(prefix + path)

    assert _spans(exporter) == []


def test_a_session_excluded_from_export_can_be_recognised(
    exporter: InMemorySpanExporter, tmp_path: Path
) -> None:
    trace.get_tracer_provider().add_span_processor(telemetry._make_session_id_processor())

    TestClient(_app(tmp_path)).get(f"/v1/sessions/{_SESSION}")

    assert _attributes(exporter)["session.id"] == _SESSION


def test_disabled_telemetry_emits_no_span(
    exporter: InMemorySpanExporter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_TELEMETRY_ENABLED")

    response = TestClient(_app(tmp_path)).get(f"/v1/sessions/{_SESSION}")

    assert response.status_code == 200
    assert _spans(exporter) == []


def test_websockets_pass_through(exporter: InMemorySpanExporter, tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)).websocket_connect("/v1/ws") as websocket:
        assert websocket.receive_text() == "hi"

    assert _spans(exporter) == []


async def test_create_app_wires_the_middleware(
    exporter: InMemorySpanExporter, client: httpx.AsyncClient
) -> None:
    await client.get("/health")
    await client.get(f"/v1/sessions/{_SESSION}")

    (span,) = _spans(exporter)
    assert (span.attributes or {})["http.route"] == "/v1/sessions/{session_id}"


async def test_streamed_chunks_are_forwarded_as_they_arrive(
    exporter: InMemorySpanExporter,
) -> None:
    sent: list[bytes] = []
    seen_by_client: list[list[bytes]] = []

    async def chunks() -> AsyncIterator[bytes]:
        yield b"one"
        seen_by_client.append(list(sent))
        yield b"two"

    app = FastAPI()

    @app.get("/v1/stream")
    async def stream() -> StreamingResponse:
        return StreamingResponse(chunks(), media_type="text/event-stream")

    app.add_middleware(ServerHttpSpanMiddleware)

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if body := message.get("body"):
            sent.append(body)

    scope = {
        "type": "http",
        "asgi": {"spec_version": "2.4"},
        "method": "GET",
        "path": "/v1/stream",
        "query_string": b"",
        "headers": [],
    }
    await app(scope, receive, send)

    assert seen_by_client == [[b"one"]]
    assert _attributes(exporter)["http.status_code"] == 200
