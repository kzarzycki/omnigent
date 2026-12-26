"""Server-side ``WSTunnelTransport`` — httpx transport that tunnels
HTTP through a runner's WebSocket (Phase 4).

Per ``designs/RUNNER.md`` §3 "Sketch of the adapters", this is an
``httpx.AsyncBaseTransport`` subclass. Every existing call site
that uses ``httpx.AsyncClient`` keeps working unchanged — only the
transport object handed to the client differs.

Wire flow per request:
1. Allocate a fresh ``req_id`` (uuid4 hex).
2. Open reassembly state in the registry.
3. Send a :class:`RequestFrame` over the runner's WebSocket.
4. Await the :class:`ResponseHeadFrame` for status + headers.
5. Stream :class:`ResponseBodyFrame` chunks until
   :class:`ResponseEndFrame` or session abort.
6. Close the request in the registry.

If the runner is offline (no session in registry) → raise
``httpx.ConnectError``. If the tunnel closes mid-request → the
abort propagates as a ``ConnectionError`` from the body iterator.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Mapping

import httpx

from omnigent.runner.transports.ws_tunnel.frames import (
    BODY_CHUNK_MAX_BYTES,
    CAP_REQUEST_BODY_CHUNKS,
    CHUNKED_BODY_ENCODING,
    RUNNER_IDLE_SHUTDOWN_CLOSE_REASON,
    PendingBodyChunk,
    RequestCancelFrame,
    RequestFrame,
    ResponseBodyFrame,
    body_chunk_slices,
    decode_body,
    encode_body,
    encode_frame,
)
from omnigent.runner.transports.ws_tunnel.registry import (
    RequestState,
    RunnerSession,
    TunnelRegistry,
)

# A session event sent to the runner: a user message, approval, or other input
# that can start work there.
_SESSION_EVENTS_PATH = re.compile(r"^/v1/sessions/[^/]+/events$")
# Upper bound for best-effort request.cancel delivery during cleanup so a
# stalled session loop never blocks caller cancellation or timeout handling.
_CANCEL_SEND_TIMEOUT_S = 1.0


class RunnerClosedIdleError(httpx.ConnectError, ConnectionError):
    """The runner exited idle without taking the request, so it may be sent again.

    A runner takes no request once it has decided to exit, and its close frame
    follows every response it will send: a request without one was never run.
    """


# Runners whose tunnel ended with their own idle exit, for requests made once it is gone.
# ponytail: one id per idle exit for the life of the process; cap it if it shows.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique runner ids
_exited_idle: set[str] = set()


def note_idle_exit(runner_id: str) -> None:
    """Record that *runner_id* closed its tunnel because it was idle."""
    _exited_idle.add(runner_id)


def _offline_error(runner_id: str, message: str) -> httpx.ConnectError:
    if runner_id in _exited_idle:
        return RunnerClosedIdleError(f"runner {runner_id!r} exited idle")
    return httpx.ConnectError(message)


def _timeout_seconds(request: httpx.Request, key: str) -> float | None:
    """Return a non-negative timeout in seconds from *request*'s httpx extensions."""
    timeout = request.extensions.get("timeout")
    if not isinstance(timeout, Mapping):
        return None
    value = timeout.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
        return float(value)
    return None


async def _send_cancel_best_effort(
    registry: TunnelRegistry,
    session: RunnerSession,
    req_id: str,
    *,
    reason: str,
) -> None:
    """Ask the runner to abort an in-flight request without raising on cleanup."""
    if not registry.request_is_open(session, req_id):
        return
    try:
        async with asyncio.timeout(_CANCEL_SEND_TIMEOUT_S):
            await registry.send_text(
                session,
                encode_frame(RequestCancelFrame(id=req_id, reason=reason)),
            )
    except Exception:  # noqa: BLE001 — best-effort cleanup
        pass


class _TunneledByteStream(httpx.AsyncByteStream):
    """Adapts the registry's body queue into an ``httpx.AsyncByteStream``."""

    def __init__(
        self,
        registry: TunnelRegistry,
        runner_id: str,
        req_id: str,
        state: RequestState,
        *,
        request: httpx.Request | None = None,
        read_timeout: float | None = None,
    ) -> None:
        self._registry = registry
        self._runner_id = runner_id
        self._req_id = req_id
        self._state = state
        self._request = request
        self._read_timeout = read_timeout

    async def __aiter__(self) -> AsyncIterator[bytes]:
        state = self._state
        try:
            while True:
                if self._read_timeout is not None:
                    try:
                        async with asyncio.timeout(self._read_timeout):
                            item = await state.body_queue.get()
                    except TimeoutError as exc:
                        await _send_cancel_best_effort(
                            self._registry,
                            state.session,
                            self._req_id,
                            reason="request_timeout",
                        )
                        raise httpx.ReadTimeout(
                            f"runner {self._runner_id!r} timed out reading response body",
                            request=self._request,
                        ) from exc
                else:
                    item = await state.body_queue.get()
                if state.aborted_with is not None:
                    raise state.aborted_with
                if item is None:
                    # Sentinel: end-event signalled, no more chunks.
                    break
                # Mypy/runtime: item must be a ResponseBodyFrame here.
                if isinstance(item, ResponseBodyFrame):
                    yield decode_body(item.body, item.encoding)
        finally:
            self._registry.close_request(
                self._runner_id,
                self._req_id,
                session=state.session,
            )

    async def aclose(self) -> None:
        # Close the request from the caller side — typically called
        # when the consumer's ``async with`` exits early (e.g. SSE
        # client disconnect). The transport translates this into a
        # request.cancel frame so the runner aborts.
        state = self._state
        await _send_cancel_best_effort(
            self._registry,
            state.session,
            self._req_id,
            reason="client_disconnected",
        )
        self._registry.close_request(
            self._runner_id,
            self._req_id,
            session=state.session,
        )


# A request extension: a caller that gives up before the head wants the request dropped
# if still queued, and stopped on the runner otherwise. Others keep being delivered.
CANCEL_ON_ABANDON = "runner_tunnel_cancel_on_abandon"


class WSTunnelTransport(httpx.AsyncBaseTransport):
    """httpx transport that tunnels each request through a runner WebSocket.

    Construct one transport per (registry, runner_id) pair (or share
    one via a thin lookup that resolves runner_id per request — that's
    a higher-level routing concern, not this transport's).

    :param registry: The :class:`TunnelRegistry` that owns the runner's
        live WebSocket and reassembly state.
    :param runner_id: Which runner this transport routes to.
    """

    def __init__(self, registry: TunnelRegistry, runner_id: str) -> None:
        self._registry = registry
        self._runner_id = runner_id

    async def wait_for_runner(self, timeout_s: float) -> bool:
        """
        Wait until this transport's runner has a live tunnel or the timeout expires.

        Lets a caller that just saw the runner go offline park until it
        re-registers, instead of retrying requests on a fixed interval.

        :param timeout_s: Maximum seconds to wait, e.g. ``90.0``.
        :returns: ``True`` when the runner is registered when the wait ends.
        """
        return (
            await self._registry.wait_for_runner(self._runner_id, timeout_s=timeout_s) is not None
        )

    def connection_generation(self) -> int | None:
        """The generation of the runner's tunnel connection here; ``None`` when not connected."""
        session = self._registry.get(self._runner_id)
        return session.generation if session is not None else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        session = self._registry.get(self._runner_id)
        if session is None:
            # The runner is offline. Raising ConnectError matches
            # what httpx would emit for a TCP connect failure, so
            # the call site's exception handling for "runner went
            # away" is identical to "TCP connect refused."
            raise _offline_error(self._runner_id, f"runner {self._runner_id!r} is offline")

        req_id = uuid.uuid4().hex
        cancel_on_abandon = request.extensions.get(CANCEL_ON_ABANDON) is True
        # Read the request body up front. A small one rides inside the request frame;
        # a large one follows it as binary chunks when the runner accepts them.
        body = await request.aread() if request.content else b""

        try:
            state = self._registry.open_request(
                self._runner_id,
                req_id,
                generation=request.extensions.get("runner_tunnel_generation"),
            )
        except KeyError as exc:
            raise _offline_error(
                self._runner_id, f"runner {self._runner_id!r} is offline"
            ) from exc
        write_timeout = _timeout_seconds(request, "write")
        read_timeout = _timeout_seconds(request, "read")
        request_sent = False
        try:
            frame = RequestFrame(
                id=req_id,
                method=request.method,
                path=request.url.path,
                query_string=request.url.query.decode("utf-8"),
                headers=[[k, v] for k, v in request.headers.items()],
                # Best-effort hint for streaming responses;
                # not load-bearing on the runner side.
                stream=True,
            )
            body_chunks: list[PendingBodyChunk] = []
            if (
                len(body) > BODY_CHUNK_MAX_BYTES
                and CAP_REQUEST_BODY_CHUNKS in state.session.hello.capabilities
            ):
                # Raw bytes in bounded messages: no JSON or base64 copy of the body, and
                # compressing each message holds the loop only briefly.
                frame.encoding = CHUNKED_BODY_ENCODING
                frame.body_length = len(body)
                body_chunks = body_chunk_slices(req_id, body)
            elif body:
                content_type = request.headers.get("content-type", "application/json")
                frame.body, frame.encoding = encode_body(body, content_type)
            # Mark as potentially sent before awaiting send: send schedules
            # enqueueing on the owner loop before awaiting the ack, so a write
            # timeout or cancellation can still deliver the request.
            request_sent = True
            tracked_id = req_id if cancel_on_abandon else None
            send_coro = (
                self._registry.send_request(
                    state.session, encode_frame(frame), body_chunks, request_id=tracked_id
                )
                if body_chunks
                else self._registry.send_text(
                    state.session, encode_frame(frame), request_id=tracked_id
                )
            )
            if write_timeout is not None:
                try:
                    async with asyncio.timeout(write_timeout):
                        await send_coro
                except TimeoutError as exc:
                    raise httpx.WriteTimeout(
                        f"runner {self._runner_id!r} timed out sending request",
                        request=request,
                    ) from exc
            else:
                await send_coro
            if request.method == "POST" and _SESSION_EVENTS_PATH.match(request.url.path):
                self._registry.note_work_dispatched(self._runner_id)
            # Block until the response head arrives (or the tunnel
            # aborts the request / httpx read timeout fires).
            if read_timeout is not None:
                try:
                    async with asyncio.timeout(read_timeout):
                        head = await state.head_future
                except TimeoutError as exc:
                    raise httpx.ReadTimeout(
                        f"runner {self._runner_id!r} timed out waiting for response head",
                        request=request,
                    ) from exc
            else:
                head = await state.head_future
        except BaseException as exc:
            # Notify the runner to cancel an already-sent request before dropping
            # the local slot so a timed-out or disconnected caller does not leave
            # runner work (or its ingest gate) wedged.
            if cancel_on_abandon:
                self._registry.cancel_request(self._runner_id, req_id, state.session)
            else:
                try:
                    if request_sent:
                        reason = (
                            "request_timeout"
                            if isinstance(exc, httpx.TimeoutException)
                            else "client_disconnected"
                        )
                        await _send_cancel_best_effort(
                            self._registry, state.session, req_id, reason=reason
                        )
                finally:
                    self._registry.close_request(self._runner_id, req_id, session=state.session)
            # No response head before the runner's idle close: it never took the request.
            if (
                isinstance(exc, ConnectionError)
                and state.session.peer_close_reason == RUNNER_IDLE_SHUTDOWN_CLOSE_REASON
            ):
                raise RunnerClosedIdleError(
                    "runner exited idle before taking the request"
                ) from exc
            raise

        # Wrap the body queue as an httpx AsyncByteStream. The stream
        # owns close_request() — cleanup happens when the response
        # iterator finishes or the consumer's `async with` exits.
        stream = _TunneledByteStream(
            self._registry,
            self._runner_id,
            req_id,
            state,
            request=request,
            read_timeout=read_timeout,
        )
        return httpx.Response(
            status_code=head.status,
            headers=[(k, v) for k, v in head.headers],
            stream=stream,
            request=request,
            extensions={
                "omnigent_runner_connection": {
                    "runner_id": state.session.runner_id,
                    "runner_version": state.session.hello.runner_version,
                    "connection_id": state.session.hello.connection_id,
                    "generation": state.session.generation,
                }
            },
        )

    async def aclose(self) -> None:
        # Nothing to close — the transport doesn't own connections;
        # the registry does. Implementing this lets httpx call it
        # without exploding.
        pass
