"""Unit tests for :mod:`omnigent.server._route_index`."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Host, Match, Mount, Route, WebSocketRoute
from starlette.types import Scope

from omnigent.planes.routes import retain_routes
from omnigent.server._route_index import (
    _UNMATCHED_OPERATION,
    _UNMATCHED_ROUTE_TEMPLATE,
    CompiledRouteIndex,
)


def _linear_resolve(routes: list[BaseRoute], scope: Scope) -> tuple[str, str, str | None]:
    """Reference Starlette linear scan matching the original middleware logic."""
    for route in routes:
        match, child_scope = route.matches(scope)
        if match == Match.FULL:
            path_params = child_scope.get("path_params") or {}
            session_id = path_params.get("session_id") or path_params.get("conversation_id")
            return (
                getattr(route, "name", None) or _UNMATCHED_OPERATION,
                getattr(route, "path", _UNMATCHED_ROUTE_TEMPLATE),
                str(session_id) if session_id is not None else None,
            )
    return _UNMATCHED_OPERATION, _UNMATCHED_ROUTE_TEMPLATE, None


def _http_scope(
    method: str,
    path: str,
    *,
    root_path: str = "",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Scope:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": root_path,
        "headers": headers or [],
    }


def test_compiled_route_index_matches_linear_scan_across_route_shapes() -> None:
    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/sessions")
    def list_sessions() -> list[str]:
        return []

    @app.get("/v1/sessions/{session_id}")
    def get_session(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @app.patch("/v1/sessions/{session_id}")
    def patch_session(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @app.post("/v1/sessions/{session_id}/events")
    def post_events(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @app.get("/v1/files/{file_path:path}")
    def get_file(file_path: str) -> dict[str, str]:
        return {"path": file_path}

    @app.get("/{dynamic_root}/status")
    def dynamic_root_status(dynamic_root: str) -> dict[str, str]:
        return {"root": dynamic_root}

    sub_app = FastAPI()

    @sub_app.get("/ping")
    def sub_ping() -> dict[str, str]:
        return {"ok": "1"}

    app.mount("/sub", sub_app)

    async def ws_endpoint(websocket: object) -> None:
        return None

    app.router.routes.append(WebSocketRoute("/v1/sessions/updates", endpoint=ws_endpoint))

    index = CompiledRouteIndex()
    routes = list(app.router.routes)

    cases = [
        _http_scope("GET", "/health"),
        _http_scope("POST", "/health"),
        _http_scope("GET", "/v1/sessions"),
        _http_scope("GET", "/v1/sessions/abc123"),
        _http_scope("PATCH", "/v1/sessions/abc123"),
        _http_scope("DELETE", "/v1/sessions/abc123"),
        _http_scope("POST", "/v1/sessions/abc123/events"),
        _http_scope("GET", "/v1/files/a/b/c.txt"),
        _http_scope("GET", "/tenant/status"),
        _http_scope("GET", "/sub/ping"),
        _http_scope("GET", "/v1/sessions/updates"),
        _http_scope("GET", "/does/not/exist"),
        _http_scope("GET", "/prefix/health", root_path="/prefix"),
        _http_scope("GET", "/prefix/v1/sessions/abc", root_path="/prefix"),
    ]
    for scope in cases:
        assert index.resolve(routes, scope) == _linear_resolve(routes, scope), scope


def test_compiled_route_index_preserves_first_match_wins_precedence() -> None:
    async def endpoint(request: object) -> object:
        return request

    # Dynamic route declared BEFORE static route on the same path must win,
    # matching Starlette's linear scan.
    routes: list[BaseRoute] = [
        Route("/items/{item_id}", endpoint=endpoint, methods=["GET"], name="dynamic_first"),
        Route("/items/special", endpoint=endpoint, methods=["GET"], name="static_second"),
        Mount("/catch", routes=[Route("/x", endpoint=endpoint, methods=["GET"])], name="mounted"),
    ]
    index = CompiledRouteIndex()
    assert index.resolve(routes, _http_scope("GET", "/items/special")) == (
        "dynamic_first",
        "/items/{item_id}",
        None,
    )
    assert index.resolve(routes, _http_scope("GET", "/catch/x")) == ("mounted", "/catch", None)


def test_compiled_route_index_rebuilds_when_routes_change() -> None:
    async def endpoint(request: object) -> object:
        return request

    routes: list[BaseRoute] = [Route("/a", endpoint=endpoint, methods=["GET"], name="route_a")]
    index = CompiledRouteIndex()
    rebuild_count = 0
    real_rebuild = index._rebuild

    def _counting_rebuild(current_routes: list[BaseRoute]) -> None:
        nonlocal rebuild_count
        rebuild_count += 1
        real_rebuild(current_routes)

    index._rebuild = _counting_rebuild  # type: ignore[method-assign]

    assert index.resolve(routes, _http_scope("GET", "/a")) == ("route_a", "/a", None)
    assert rebuild_count == 1
    # Repeated lookups against unchanged routes must reuse the compiled index.
    assert index.resolve(routes, _http_scope("GET", "/b")) == (
        _UNMATCHED_OPERATION,
        _UNMATCHED_ROUTE_TEMPLATE,
        None,
    )
    assert rebuild_count == 1

    routes.append(Route("/b", endpoint=endpoint, methods=["GET"], name="route_b"))
    assert index.resolve(routes, _http_scope("GET", "/b")) == ("route_b", "/b", None)
    assert rebuild_count == 2

    # Same-length in-place swap in the middle of the route list must rebuild once.
    routes.append(Route("/c", endpoint=endpoint, methods=["GET"], name="route_c"))
    assert index.resolve(routes, _http_scope("GET", "/b")) == ("route_b", "/b", None)
    assert rebuild_count == 3
    assert index.resolve(routes, _http_scope("GET", "/c")) == ("route_c", "/c", None)
    assert rebuild_count == 3

    routes[1] = Route("/b_swapped", endpoint=endpoint, methods=["GET"], name="route_b_swapped")
    assert index.resolve(routes, _http_scope("GET", "/b")) == (
        _UNMATCHED_OPERATION,
        _UNMATCHED_ROUTE_TEMPLATE,
        None,
    )
    assert rebuild_count == 4
    assert index.resolve(routes, _http_scope("GET", "/b_swapped")) == (
        "route_b_swapped",
        "/b_swapped",
        None,
    )
    assert rebuild_count == 4


def test_compiled_route_index_resolves_included_and_nested_routers_in_tables() -> None:
    app = FastAPI()

    inner = APIRouter()

    @inner.get("/sessions/{session_id}")
    def get_nested_session(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @inner.get("/status")
    def nested_status() -> dict[str, str]:
        return {"ok": "yes"}

    outer = APIRouter()
    outer.include_router(inner, prefix="/nested")

    @outer.get("/sessions/{session_id}/events")
    def list_events(session_id: str) -> dict[str, str]:
        return {"id": session_id}

    @outer.get("/healthz")
    def router_health() -> dict[str, str]:
        return {"ok": "yes"}

    @outer.websocket("/ws/{session_id}")
    async def ws_endpoint(websocket: object) -> None:
        return None

    app.include_router(outer, prefix="/v1")

    index = CompiledRouteIndex()
    routes = list(app.router.routes)

    assert index.resolve(routes, _http_scope("GET", "/v1/healthz")) == (
        "router_health",
        "/v1/healthz",
        None,
    )
    assert index.resolve(routes, _http_scope("GET", "/v1/sessions/sess_123/events")) == (
        "list_events",
        "/v1/sessions/{session_id}/events",
        "sess_123",
    )
    assert index.resolve(routes, _http_scope("GET", "/v1/nested/status")) == (
        "nested_status",
        "/v1/nested/status",
        None,
    )
    assert index.resolve(routes, _http_scope("GET", "/v1/nested/sessions/sess_456")) == (
        "get_nested_session",
        "/v1/nested/sessions/{session_id}",
        "sess_456",
    )
    assert index.resolve(
        routes, _http_scope("GET", "/base/v1/nested/sessions/sess_789", root_path="/base")
    ) == (
        "get_nested_session",
        "/v1/nested/sessions/{session_id}",
        "sess_789",
    )
    # WebSocket routes inside included routers are skipped, not matched as HTTP.
    assert index.resolve(routes, _http_scope("GET", "/v1/ws/sess_123")) == (
        _UNMATCHED_OPERATION,
        _UNMATCHED_ROUTE_TEMPLATE,
        None,
    )
    # Included routes must land in the static/dynamic tables, never the fallback list.
    assert index._fallback == []
    assert ("GET", "/v1/healthz") in index._static
    assert ("GET", "/v1/nested/status") in index._static
    assert ("GET", 4, "v1") in index._dynamic


def test_compiled_route_index_preserves_first_match_wins_across_included_routers() -> None:
    app = FastAPI()

    first = APIRouter()

    @first.get("/items/{item_id}")
    def dynamic_first(item_id: str) -> dict[str, str]:
        return {"id": item_id}

    second = APIRouter()

    @second.get("/items/special")
    def static_second() -> dict[str, str]:
        return {"id": "special"}

    app.include_router(first, prefix="/v1")
    app.include_router(second, prefix="/v1")

    index = CompiledRouteIndex()
    routes = list(app.router.routes)

    assert index.resolve(routes, _http_scope("GET", "/v1/items/special")) == (
        "dynamic_first",
        "/v1/items/{item_id}",
        None,
    )


def test_compiled_route_index_rebuilds_when_included_router_is_pruned() -> None:
    app = FastAPI()
    router = APIRouter()

    @router.get("/keep")
    def keep_route() -> dict[str, str]:
        return {"ok": "yes"}

    @router.get("/drop")
    def drop_route() -> dict[str, str]:
        return {"ok": "no"}

    app.include_router(router, prefix="/v1")

    index = CompiledRouteIndex()
    assert index.resolve(app.router.routes, _http_scope("GET", "/v1/drop")) == (
        "drop_route",
        "/v1/drop",
        None,
    )

    retain_routes(app.router.routes, lambda route: getattr(route, "path", "") != "/v1/drop")

    assert index.resolve(app.router.routes, _http_scope("GET", "/v1/drop")) == (
        _UNMATCHED_OPERATION,
        _UNMATCHED_ROUTE_TEMPLATE,
        None,
    )
    assert index.resolve(app.router.routes, _http_scope("GET", "/v1/keep")) == (
        "keep_route",
        "/v1/keep",
        None,
    )


def test_compiled_route_index_honors_custom_matches_on_included_api_route() -> None:
    class PreviewHeaderRoute(APIRoute):
        def matches(self, scope: Scope) -> tuple[Match, Scope]:
            if dict(scope.get("headers", [])).get(b"x-preview") != b"yes":
                return Match.NONE, {}
            return super().matches(scope)

    app = FastAPI()

    preview = APIRouter(route_class=PreviewHeaderRoute)

    @preview.get("/items/special")
    def preview_special() -> dict[str, str]:
        return {"variant": "preview"}

    ordinary = APIRouter()

    @ordinary.get("/items/special")
    def ordinary_special() -> dict[str, str]:
        return {"variant": "ordinary"}

    app.include_router(preview, prefix="/v1")
    app.include_router(ordinary, prefix="/v1")

    index = CompiledRouteIndex()
    routes = list(app.router.routes)

    # Without the header, the preview route declines and the later ordinary route wins.
    assert index.resolve(routes, _http_scope("GET", "/v1/items/special")) == (
        "ordinary_special",
        "/v1/items/special",
        None,
    )
    # With the header, the earlier preview route wins.
    assert index.resolve(
        routes,
        _http_scope("GET", "/v1/items/special", headers=[(b"x-preview", b"yes")]),
    ) == (
        "preview_special",
        "/v1/items/special",
        None,
    )


def test_compiled_route_index_handles_pathless_host_route_and_root_mount() -> None:
    app = FastAPI()
    child = FastAPI()
    app.router.routes.append(Host("example.org", app=child, name="by_host"))
    app.router.routes.append(Mount("", app=child, name="root_mount"))

    index = CompiledRouteIndex()
    routes = list(app.router.routes)

    assert index.resolve(
        routes,
        _http_scope("GET", "/anything", headers=[(b"host", b"example.org")]),
    ) == ("by_host", _UNMATCHED_ROUTE_TEMPLATE, None)
    assert index.resolve(
        routes,
        _http_scope("GET", "/anything", headers=[(b"host", b"other.org")]),
    ) == ("root_mount", "", None)
