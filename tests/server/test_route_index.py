"""Unit tests for :mod:`omnigent.server._route_index`."""

from __future__ import annotations

from fastapi import FastAPI
from starlette.routing import BaseRoute, Match, Mount, Route, WebSocketRoute
from starlette.types import Scope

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


def _http_scope(method: str, path: str, *, root_path: str = "") -> Scope:
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": root_path,
        "headers": [],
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
