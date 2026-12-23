"""An ``omnigent.server.http`` telemetry span for each server HTTP request.

A plain ASGI middleware, so response bodies (SSE included) pass through
unbuffered and websockets are untouched. It is inert unless telemetry is
enabled. When FastAPI instrumentation is installed too, this span is a child of
its server span.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from omnigent.runtime import telemetry
from omnigent.server._route_index import CompiledRouteIndex

_PROBE_PATHS = frozenset({"/health", "/metrics"})
# First path segments the API owns. Anything else that lands on the web UI
# mount at "/" is the SPA shell or one of its assets.
_API_SEGMENTS = frozenset({"v1", "api", "auth", "oauth", ".well-known"})


class ServerHttpSpanMiddleware:
    """Emit one span per HTTP request, except probes and static files.

    Register it inside ``BasePathMiddleware``, so paths arrive without the
    deployment's base path, and outside the rest, so their rejections are seen.

    :param app: The wrapped ASGI application.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self._route_index = CompiledRouteIndex()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not telemetry.telemetry_enabled() or path in _PROBE_PATHS:
            await self.app(scope, receive, send)
            return
        # Resolved here: an inner middleware may copy the scope, which would
        # hide the route the router matches from this layer.
        _, route, _ = self._route_index.resolve(scope["app"].router.routes, scope)
        # The "/" mount's template is empty.
        if not route and path.split("/")[1] not in _API_SEGMENTS:
            await self.app(scope, receive, send)
            return

        attributes = {"http.method": scope["method"], "http.route": route or "<unmatched>"}
        if match := telemetry._SESSION_ID_IN_PATH.search(path):
            attributes["omnigent.session.id"] = match.group(1)
        status: int | None = None

        async def send_noting_status(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        # Binds ``session.id`` even without FastAPI instrumentation: the export
        # exclusion of a session is checked against that attribute.
        with (
            telemetry.session_scope(attributes.get("omnigent.session.id")),
            telemetry.span("omnigent.server.http", attributes=attributes) as span,
        ):
            try:
                await self.app(scope, receive, send_noting_status)
            except Exception:
                # The server answers 500 to an exception nothing handled.
                status = status or 500
                raise
            finally:
                if status is not None:
                    span.set_attribute("http.status_code", status)
                    if status >= 500:
                        from opentelemetry.trace import StatusCode

                        span.set_status(StatusCode.ERROR)
