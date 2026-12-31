"""The server's uvicorn WebSocket protocol: terminal attach compression level by route."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
import uvicorn
from uvicorn.server import ServerState
from websockets.asyncio.client import ClientConnection, connect
from websockets.datastructures import Headers
from websockets.extensions.permessage_deflate import PerMessageDeflate

from omnigent.server.websocket_protocol import (
    TERMINAL_ATTACH_DEFLATE_LEVEL,
    OmnigentWebSocketProtocol,
    set_ping_interval,
)
from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs
from tests._helpers.polling import poll_until_async

# What browsers send when they open a WebSocket.
_BROWSER_OFFER = Headers(
    {"Sec-WebSocket-Extensions": "permessage-deflate; client_max_window_bits"}
)


async def _app(scope: object, receive: object, send: object) -> None:
    """Never called: these tests stop at the handshake's extension negotiation."""


async def _negotiate(
    path: str, *, deflate: bool = True
) -> tuple[str | None, list[PerMessageDeflate]]:
    """Negotiate a browser's offer on *path* with the launchers' uvicorn settings."""
    settings = {**uvicorn_tunnel_kwargs(), "ws_per_message_deflate": deflate}
    config = uvicorn.Config(_app, **settings)
    config.load()
    assert config.ws_protocol_class is OmnigentWebSocketProtocol
    protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
    protocol.scope = {"path": path}  # type: ignore[typeddict-item]
    header, extensions = protocol.process_extensions(_BROWSER_OFFER, protocol.available_extensions)
    assert all(isinstance(extension, PerMessageDeflate) for extension in extensions)
    return header, extensions  # type: ignore[return-value]


@pytest.mark.parametrize(
    "path",
    [
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
        # Behind a base path, uvicorn's scope path keeps the prefix.
        "/absproxy/8080/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach",
    ],
)
async def test_terminal_attach_compresses_at_level_one(path: str) -> None:
    header, extensions = await _negotiate(path)
    assert header == "permessage-deflate"
    assert [extension.compress_settings for extension in extensions] == [{"level": 1}]
    assert TERMINAL_ATTACH_DEFLATE_LEVEL == 1


@pytest.mark.parametrize(
    "path",
    [
        "/v1/runners/runner_1/tunnel",
        "/v1/sessions/conv_abc/resources/chrome_browser/attach",
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach/extra",
    ],
)
async def test_other_routes_keep_uvicorn_default_compression(path: str) -> None:
    header, extensions = await _negotiate(path)
    assert header == "permessage-deflate"
    assert [extension.compress_settings for extension in extensions] == [{}]


async def test_compression_turned_off_stays_off_for_terminals() -> None:
    header, extensions = await _negotiate(
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/attach", deflate=False
    )
    assert (header, extensions) == (None, [])


class _PingCounter(ClientConnection):
    """A client that counts the server's pings."""

    pings = 0

    def process_event(self, event: Any) -> None:
        if getattr(getattr(event, "opcode", None), "name", "") == "PING":
            self.pings += 1
        super().process_event(event)


async def test_a_route_can_slow_and_restore_its_own_connections_pings() -> None:
    """Only the connection that asked is slowed, and it returns to the server's interval."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        assert (await receive())["type"] == "websocket.connect"
        await send({"type": "websocket.accept"})
        while (message := await receive())["type"] == "websocket.receive":
            set_ping_interval(scope, float(message["text"]) or None)
            await send({"type": "websocket.send", "text": "ok"})

    settings = uvicorn_tunnel_kwargs() | {"ws_ping_interval": 0.05}
    config = uvicorn.Config(app, port=0, lifespan="off", log_level="warning", **settings)
    server = uvicorn.Server(config)
    serving = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/"
        async with (
            connect(url, create_connection=_PingCounter) as slowed,
            connect(url, create_connection=_PingCounter) as other,
        ):
            await slowed.send("60")
            await slowed.recv()
            already_scheduled = slowed.pings + 1
            others_next = other.pings + 5
            await poll_until_async(lambda: other.pings >= others_next, timeout_s=5)
            assert slowed.pings <= already_scheduled

        async with connect(url, create_connection=_PingCounter) as restored:
            await restored.send("0.2")
            await restored.recv()
            await restored.send("0")
            await restored.recv()
            await poll_until_async(lambda: restored.pings >= 5, timeout_s=5)
    finally:
        server.should_exit = True
        await serving


def test_slowing_pings_is_a_no_op_on_another_protocol() -> None:
    set_ping_interval({"type": "websocket"}, 240)
