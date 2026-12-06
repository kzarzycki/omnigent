"""Unit tests for the WSTunnelTransport httpx transport adapter.

Tests handle_async_request, _TunneledByteStream iteration and aclose,
and error paths — all using a fake registry (no real WebSockets).
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from omnigent.runner.transports.ws_tunnel.frames import (
    HelloFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
)
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry, TunnelSession
from omnigent.runner.transports.ws_tunnel.transport import (
    WSTunnelTransport,
    _TunneledByteStream,
)


class _NoopWS:
    """Minimal WebSocket fake."""

    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


def _hello() -> HelloFrame:
    return HelloFrame(runner_version="0.1.0", frame_protocol_version=1, harnesses=[], envs=[])


def _make_request(method: str = "GET", path: str = "/health") -> httpx.Request:
    """Build a minimal httpx.Request for testing."""
    return httpx.Request(method, f"http://runner{path}")


# ── handle_async_request: offline runner ────────────────


@pytest.mark.asyncio
async def test_handle_async_request_raises_connect_error_when_offline() -> None:
    """Offline runner raises httpx.ConnectError."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")

    with pytest.raises(httpx.ConnectError, match="offline"):
        await transport.handle_async_request(_make_request())


@pytest.mark.asyncio
async def test_handle_async_request_raises_connect_error_on_race() -> None:
    """Runner going offline between get() and open_request() raises ConnectError."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    # Deregister between get and open_request — simulate a race.
    reg.deregister("r1")

    with pytest.raises(httpx.ConnectError, match="offline"):
        await transport.handle_async_request(_make_request())


@pytest.mark.asyncio
async def test_handle_async_request_rejects_replaced_generation() -> None:
    reg = TunnelRegistry()
    old = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    request = _make_request()
    request.extensions["runner_tunnel_generation"] = old.generation
    new = reg.register("r1", _NoopWS(), _hello())

    with pytest.raises(ConnectionError, match="before request was sent"):
        await transport.handle_async_request(request)
    assert not new.in_flight
    assert new.outbound_queue.empty()


# ── handle_async_request: successful response ──────────


@pytest.mark.asyncio
async def test_wait_for_runner_resolves_on_register_and_times_out_when_absent() -> None:
    """wait_for_runner parks until the runner registers, else returns False at the deadline."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")

    assert await transport.wait_for_runner(0.05) is False

    waiter = asyncio.ensure_future(transport.wait_for_runner(5.0))
    await asyncio.sleep(0)
    reg.register("r1", _NoopWS(), _hello())
    assert await asyncio.wait_for(waiter, timeout=1.0) is True


@pytest.mark.asyncio
async def test_handle_async_request_returns_response() -> None:
    """A full request/response cycle through the transport."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    # Start the request in a task.
    request = _make_request()
    task = asyncio.create_task(transport.handle_async_request(request))

    # Wait for the request to be opened in the registry.
    await asyncio.sleep(0.01)

    # Find the open request and feed it a response.
    session = reg.get("r1")
    assert session is not None
    assert len(session.in_flight) == 1
    req_id = next(iter(session.in_flight))

    reg.route_response_frame(
        "r1", ResponseHeadFrame(id=req_id, status=200, headers=[["content-type", "text/plain"]])
    )
    reg.route_response_frame("r1", ResponseBodyFrame(id=req_id, body="hello", encoding="utf-8"))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))

    response = await task
    assert response.status_code == 200
    assert response.extensions["omnigent_runner_connection"] == {
        "runner_id": "r1",
        "runner_version": session.hello.runner_version,
        "connection_id": session.hello.connection_id,
        "generation": session.generation,
    }

    # Drain the streaming body.
    body = b""
    async for chunk in response.stream:
        body += chunk
    assert body == b"hello"

    # After iteration, the request should be closed.
    assert req_id not in session.in_flight
    replacement = reg.register("r1", _NoopWS(), _hello())
    assert response.extensions["omnigent_runner_connection"]["generation"] == session.generation
    assert replacement.generation != session.generation


@pytest.mark.asyncio
async def test_handle_async_request_with_body() -> None:
    """POST requests encode the body into the request frame."""
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    request = httpx.Request(
        "POST",
        "http://runner/v1/sessions/s1/events",
        content=b'{"role":"user"}',
        headers={"content-type": "application/json"},
    )
    task = asyncio.create_task(transport.handle_async_request(request))
    await asyncio.sleep(0.01)

    session = reg.get("r1")
    assert session is not None
    req_id = next(iter(session.in_flight))

    reg.route_response_frame("r1", ResponseHeadFrame(id=req_id, status=201))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))

    response = await task
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_response_end_before_head_aborts_request_and_releases_slot() -> None:
    """An end frame without a head must not leave the transport waiting forever."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")

    task = asyncio.create_task(transport.handle_async_request(_make_request("GET", "/bad")))
    for _ in range(100):
        if session.in_flight:
            break
        await asyncio.sleep(0)
    else:
        pytest.fail("request did not open before the bounded test window")

    req_id = next(iter(session.in_flight))
    assert reg.route_response_frame("r1", ResponseEndFrame(id=req_id)) is True

    with pytest.raises(httpx.RemoteProtocolError, match=r"before response\.head"):
        await asyncio.wait_for(task, timeout=0.2)
    assert req_id not in session.in_flight


# ── _TunneledByteStream: abort propagation ─────────────


@pytest.mark.asyncio
async def test_tunneled_byte_stream_propagates_abort() -> None:
    """A tunnel disconnect mid-stream raises the abort error.

    The stream checks ``aborted_with`` after each ``get()``, so even
    a queued body chunk that arrived before the abort is not yielded
    once the abort flag is set — the ConnectionError surfaces
    immediately.
    """
    reg = TunnelRegistry()
    reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    stream = _TunneledByteStream(reg, "r1", "req1", state)

    # Simulate head arriving then tunnel aborting.
    reg.route_response_frame("r1", ResponseHeadFrame(id="req1", status=200))
    reg.route_response_frame("r1", ResponseBodyFrame(id="req1", body="chunk1", encoding="utf-8"))

    # Now deregister to abort.
    reg.deregister("r1")

    chunks: list[bytes] = []
    with pytest.raises(ConnectionError, match="tunnel closed"):
        async for chunk in stream:
            chunks.append(chunk)

    # The abort flag is checked after get() returns, so the queued chunk
    # is discarded and the error raises before any yield.
    assert chunks == []


# ── _TunneledByteStream: aclose sends cancel ───────────


@pytest.mark.asyncio
async def test_tunneled_byte_stream_aclose_cleans_up() -> None:
    """aclose() closes the request in the registry."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req1")

    stream = _TunneledByteStream(reg, "r1", "req1", state)
    await stream.aclose()

    assert "req1" not in session.in_flight


# ── WSTunnelTransport.aclose ────────────────────────────


@pytest.mark.asyncio
async def test_transport_aclose_is_noop() -> None:
    """Transport aclose is a safe no-op."""
    reg = TunnelRegistry()
    transport = WSTunnelTransport(reg, "r1")
    await transport.aclose()  # Should not raise.


@pytest.mark.parametrize(
    ("method", "path", "reported"),
    [
        pytest.param("POST", "/v1/sessions/conv_1/events", True, id="session-event"),
        pytest.param("GET", "/v1/sessions/conv_1/events", False, id="read"),
        pytest.param("POST", "/v1/sessions/conv_1/resources", False, id="other-post"),
    ],
)
@pytest.mark.asyncio
async def test_session_event_sends_report_work_dispatched(
    method: str, path: str, reported: bool
) -> None:
    """Only a session event sent to the runner counts as new work for keepalive."""
    dispatched: list[str] = []
    reg = TunnelRegistry(on_work_dispatched=dispatched.append)
    reg.register("r1", _NoopWS(), _hello())
    frame_sent = asyncio.Event()
    send_text = reg.send_text

    async def _send_text(*args: object, **kwargs: object) -> None:
        await send_text(*args, **kwargs)  # type: ignore[arg-type]
        frame_sent.set()

    reg.send_text = _send_text  # type: ignore[method-assign]
    task = asyncio.create_task(
        WSTunnelTransport(reg, "r1").handle_async_request(_make_request(method, path))
    )
    try:
        # The hook runs right after the request frame is handed to the tunnel.
        await asyncio.wait_for(frame_sent.wait(), timeout=1)
        await asyncio.sleep(0)
        assert dispatched == (["r1"] if reported else [])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_failing_work_dispatched_hook_does_not_fail_the_request() -> None:
    def _boom(_runner_id: str) -> None:
        raise RuntimeError("keepalive down")

    reg = TunnelRegistry(on_work_dispatched=_boom)
    reg.register("r1", _NoopWS(), _hello())
    task = asyncio.create_task(
        WSTunnelTransport(reg, "r1").handle_async_request(
            _make_request("POST", "/v1/sessions/conv_1/events")
        )
    )
    async with asyncio.timeout(1):
        while not (session := reg.get("r1")) or not session.in_flight:
            await asyncio.sleep(0.001)
    req_id = next(iter(session.in_flight))
    reg.route_response_frame("r1", ResponseHeadFrame(id=req_id, status=202, headers=[]))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))
    assert (await task).status_code == 202


# ── Timeouts & pre-head cancellation ───────────────────


@pytest.mark.asyncio
async def test_handle_async_request_enforces_read_timeout_and_cancels_runner() -> None:
    """A read timeout before response head raises ReadTimeout and sends request.cancel."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    request = _make_request("POST", "/v1/sessions/conv_1/events")
    request.extensions["timeout"] = {"connect": 1.0, "read": 0.03, "write": 1.0, "pool": 1.0}

    with pytest.raises(httpx.ReadTimeout, match="response head"):
        await transport.handle_async_request(request)

    assert not session.in_flight
    frames: list[str] = []
    while not session.outbound_queue.empty():
        frames.append(session.outbound_queue.get_nowait().data)
    assert len(frames) == 2
    assert '"kind": "request"' in frames[0]
    assert '"kind": "request.cancel"' in frames[1]
    assert '"reason": "request_timeout"' in frames[1]


@pytest.mark.asyncio
async def test_handle_async_request_cancellation_before_head_sends_request_cancel() -> None:
    """Cancelling an in-flight request before head sends request.cancel to the runner."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    task = asyncio.create_task(
        transport.handle_async_request(_make_request("POST", "/v1/sessions/conv_1/events"))
    )
    async with asyncio.timeout(1):
        while not session.in_flight:
            await asyncio.sleep(0.001)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not session.in_flight
    frames: list[str] = []
    while not session.outbound_queue.empty():
        frames.append(session.outbound_queue.get_nowait().data)
    assert len(frames) == 2
    assert '"kind": "request.cancel"' in frames[1]
    assert '"reason": "client_disconnected"' in frames[1]


@pytest.mark.asyncio
async def test_handle_async_request_allows_unbounded_read_when_read_timeout_is_none() -> None:
    """Streaming clients configured with read=None wait past connect/write values."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    request = _make_request("GET", "/v1/sessions/conv_1/stream")
    request.extensions["timeout"] = {"connect": 0.01, "read": None, "write": 1.0, "pool": 1.0}

    task = asyncio.create_task(transport.handle_async_request(request))
    async with asyncio.timeout(1):
        while not session.in_flight:
            await asyncio.sleep(0.001)
    await asyncio.sleep(0.03)
    req_id = next(iter(session.in_flight))
    reg.route_response_frame("r1", ResponseHeadFrame(id=req_id, status=200, headers=[]))
    reg.route_response_frame("r1", ResponseEndFrame(id=req_id))
    resp = await task
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_tunneled_byte_stream_enforces_read_timeout() -> None:
    """Body iteration honors the request's read timeout and sends request.cancel."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    state = reg.open_request("r1", "req_body_timeout")
    request = _make_request("GET", "/v1/sessions/conv_1/events")
    stream = _TunneledByteStream(
        reg, "r1", "req_body_timeout", state, request=request, read_timeout=0.03
    )

    with pytest.raises(httpx.ReadTimeout, match="response body"):
        async for _ in stream:
            pass

    assert "req_body_timeout" not in session.in_flight
    frames: list[str] = []
    while not session.outbound_queue.empty():
        frames.append(session.outbound_queue.get_nowait().data)
    assert len(frames) == 1
    assert '"kind": "request.cancel"' in frames[0]
    assert '"reason": "request_timeout"' in frames[0]


@pytest.mark.asyncio
async def test_handle_async_request_enforces_write_timeout_and_cancels_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write timeout raises WriteTimeout, closes the slot, and sends request.cancel."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    transport = WSTunnelTransport(reg, "r1")
    real_send_text = reg.send_text

    async def _stalled_request_send(sess: TunnelSession, text: str) -> None:
        if '"kind": "request"' in text:
            await asyncio.Future()
        await real_send_text(sess, text)

    monkeypatch.setattr(reg, "send_text", _stalled_request_send)
    request = _make_request("POST", "/v1/sessions/conv_1/events")
    request.extensions["timeout"] = {"connect": 1.0, "read": 1.0, "write": 0.03, "pool": 1.0}

    with pytest.raises(httpx.WriteTimeout, match="sending request"):
        await transport.handle_async_request(request)

    assert not session.in_flight
    frames: list[str] = []
    while not session.outbound_queue.empty():
        frames.append(session.outbound_queue.get_nowait().data)
    assert len(frames) == 1
    assert '"kind": "request.cancel"' in frames[0]
    assert '"reason": "request_timeout"' in frames[0]
