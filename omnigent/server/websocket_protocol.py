"""uvicorn's WebSocket protocol, with cheaper terminal compression and adjustable pings.

Browsers always offer permessage-deflate, and uvicorn answers every WebSocket
with zlib's default level. A terminal attach socket carries the pane's output to
each viewer separately, so the server compresses every viewer's copy on its event
loop. zlib level 1 takes a fraction of that CPU, for somewhat larger frames. Every
other route keeps uvicorn's negotiation unchanged.

uvicorn's ping interval is one setting for the whole server. A route that knows its
client is asleep can slow its own connection's pings with :func:`set_ping_interval`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, Final

from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
from websockets.datastructures import Headers
from websockets.extensions.base import Extension, ServerExtensionFactory
from websockets.extensions.permessage_deflate import ServerPerMessageDeflateFactory

TERMINAL_ATTACH_DEFLATE_LEVEL: Final[int] = 1
_TERMINAL_ATTACH_PATH: Final = re.compile(r"/v1/sessions/[^/]+/resources/terminals/[^/]+/attach$")
_TERMINAL_ATTACH_EXTENSIONS: Final[Sequence[ServerExtensionFactory]] = (
    ServerPerMessageDeflateFactory(compress_settings={"level": TERMINAL_ATTACH_DEFLATE_LEVEL}),
)
_PING_INTERVAL_EXTENSION: Final[str] = "omnigent.ping_interval"


def set_ping_interval(scope: Mapping[str, Any], interval_s: float | None) -> None:
    """Change how often the server pings one connection, from its next ping on.

    Does nothing on a server that doesn't use :class:`OmnigentWebSocketProtocol`.

    :param scope: The connection's ASGI scope.
    :param interval_s: Seconds between pings; ``None`` restores the server's own.
    """
    set_interval = (scope.get("extensions") or {}).get(_PING_INTERVAL_EXTENSION)
    if set_interval is not None:
        set_interval(interval_s)


class OmnigentWebSocketProtocol(WebSocketProtocol):
    """uvicorn's protocol with level 1 terminal compression and a per-connection ping interval."""

    async def run_asgi(self) -> None:
        """Offer the connection's ping interval to the application, then run it."""
        server_interval = self.ping_interval

        def set_interval(interval_s: float | None) -> None:
            # A server that turned pings off has no ping task to slow.
            if server_interval is not None:
                self.ping_interval = server_interval if interval_s is None else interval_s

        self.scope["extensions"][_PING_INTERVAL_EXTENSION] = set_interval  # type: ignore[index,typeddict-unknown-key]
        await super().run_asgi()

    def process_extensions(  # type: ignore[override]
        self,
        headers: Headers,
        available_extensions: Sequence[ServerExtensionFactory] | None,
    ) -> tuple[str | None, list[Extension]]:
        """Negotiate extensions for this handshake, after uvicorn has built its scope.

        :param headers: The client's handshake request headers.
        :param available_extensions: What the server offers; empty when the launcher
            turned compression off, which then stays off for terminals too.
        :returns: The response's extensions header and the accepted extensions.
        """
        path = (getattr(self, "scope", None) or {}).get("path", "")
        if available_extensions and _TERMINAL_ATTACH_PATH.search(path):
            available_extensions = _TERMINAL_ATTACH_EXTENSIONS
        return WebSocketProtocol.process_extensions(headers, available_extensions)
