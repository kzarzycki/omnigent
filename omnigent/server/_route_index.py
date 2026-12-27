"""Pre-indexed O(1) route lookup for HTTP audit and metrics middleware.

Replaces the per-request O(N) linear scan over ``app.router.routes`` in
``_resolve_audit_route`` while preserving Starlette's exact first-match-wins
semantics (including path parameters, HTTP methods, ``{param:path}`` catch-alls,
and mounted sub-apps).
"""

from __future__ import annotations

import operator
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass
from typing import Any

from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Match, Route, WebSocketRoute, get_route_path

from omnigent.planes.routes import iter_effective_routes, original_route

try:
    from fastapi.routing import (
        _FASTAPI_EFFECTIVE_ROUTE_CONTEXT_KEY,
        _FASTAPI_SCOPE_KEY,
    )
except ImportError:  # fastapi < 0.162
    _FASTAPI_SCOPE_KEY = "fastapi"
    _FASTAPI_EFFECTIVE_ROUTE_CONTEXT_KEY = "effective_route_context"

_UNMATCHED_OPERATION = "unmatched"
_UNMATCHED_ROUTE_TEMPLATE = "<unmatched>"
_STANDARD_ROUTE_MATCHERS = (Route.matches, APIRoute.matches)


def _has_custom_matches(route: Route) -> bool:
    return type(route).matches not in _STANDARD_ROUTE_MATCHERS or "matches" in route.__dict__


def _match_route(
    route: Any, scope: MutableMapping[str, Any]
) -> tuple[Match, MutableMapping[str, Any]]:
    """Invoke ``route.matches(scope)``, keeping custom ``APIRoute.matches`` on included routes."""
    route_context = getattr(route, "_route_context", None)
    unwrapped = original_route(route)
    if route_context is not None and isinstance(unwrapped, APIRoute):
        existing_fastapi_scope = scope.get(_FASTAPI_SCOPE_KEY)
        fastapi_scope = (
            dict(existing_fastapi_scope) if isinstance(existing_fastapi_scope, dict) else {}
        )
        fastapi_scope[_FASTAPI_EFFECTIVE_ROUTE_CONTEXT_KEY] = route_context
        match_scope = {**scope, _FASTAPI_SCOPE_KEY: fastapi_scope}
        return unwrapped.matches(match_scope)
    return route.matches(scope)


@dataclass(frozen=True, slots=True)
class _IndexedRoute:
    order: int
    route: Any
    name: str
    template: str


def _path_segments(path: str) -> tuple[int, str]:
    """Return ``(segment_count, first_segment)`` for a normalized URL path."""
    trimmed = path.strip("/")
    if not trimmed:
        return 0, ""
    first, _, rest = trimmed.partition("/")
    if not rest:
        return 1, first
    return rest.count("/") + 2, first


class CompiledRouteIndex:
    """Lazily compiled, route-list-versioned index over Starlette/FastAPI routes."""

    def __init__(self) -> None:
        self._indexed_routes: tuple[BaseRoute, ...] = ()
        self._static: dict[tuple[str, str], _IndexedRoute] = {}
        self._dynamic: dict[tuple[str, int, str], list[_IndexedRoute]] = {}
        self._fallback: list[_IndexedRoute] = []
        self._min_fallback_order: int = 0

    def _rebuild(self, routes: Sequence[BaseRoute]) -> None:
        static: dict[tuple[str, str], _IndexedRoute] = {}
        dynamic: dict[tuple[str, int, str], list[_IndexedRoute]] = {}
        fallback: list[_IndexedRoute] = []
        for order, route in enumerate(iter_effective_routes(routes)):
            unwrapped = original_route(route)
            if isinstance(unwrapped, WebSocketRoute):
                continue
            name = getattr(route, "name", None) or _UNMATCHED_OPERATION
            raw_path = getattr(route, "path", None)
            template = _UNMATCHED_ROUTE_TEMPLATE if raw_path is None else raw_path
            entry = _IndexedRoute(order=order, route=route, name=name, template=template)

            if (
                not isinstance(unwrapped, Route)
                or not route.methods
                or raw_path is None
                or _has_custom_matches(unwrapped)
            ):
                fallback.append(entry)
                continue

            path = raw_path
            # Multi-segment converters like ``{rest:path}`` can match arbitrary
            # segment counts, so keep them in the small fallback list.
            if ":path}" in path:
                fallback.append(entry)
                continue

            if "{" not in path:
                for method in route.methods:
                    key = (method, path)
                    if key not in static:
                        static[key] = entry
                continue

            seg_count, first_seg = _path_segments(path)
            first_key = "" if "{" in first_seg else first_seg
            for method in route.methods:
                dynamic.setdefault((method, seg_count, first_key), []).append(entry)

        self._static = static
        self._dynamic = dynamic
        self._fallback = fallback
        self._min_fallback_order = fallback[0].order if fallback else len(routes)
        self._indexed_routes = tuple(routes)

    def _ensure_built(self, routes: Sequence[BaseRoute]) -> None:
        # Runs on every request, so compare identities without a Python-level loop.
        indexed = self._indexed_routes
        if len(indexed) != len(routes) or not all(map(operator.is_, indexed, routes)):
            self._rebuild(routes)

    def resolve(
        self,
        routes: Sequence[BaseRoute],
        scope: MutableMapping[str, Any],
    ) -> tuple[str, str, str | None]:
        """Resolve ``(operation, route_template, session_id)`` for an HTTP scope.

        Matches Starlette's first-match-wins order across static routes,
        segment-bucketed parameterized routes, and fallback mounts/wildcards.
        """
        self._ensure_built(routes)
        method = scope.get("method", "")
        path = get_route_path(scope) if scope.get("root_path") else scope.get("path", "")

        best_order: int | None = None
        best_result: tuple[str, str, str | None] | None = None

        # Fast path 1: exact static route (O(1) dict lookup, no regex).
        static_entry = self._static.get((method, path))
        if static_entry is not None:
            best_order = static_entry.order
            best_result = (static_entry.name, static_entry.template, None)

        # Fast path 2: parameterized routes with matching (method, seg_count, first_seg).
        seg_count, first_seg = _path_segments(path)
        for bucket_first in (first_seg, "") if first_seg else ("",):
            bucket = self._dynamic.get((method, seg_count, bucket_first))
            if not bucket:
                continue
            for entry in bucket:
                if best_order is not None and entry.order >= best_order:
                    break
                try:
                    match, child_scope = entry.route.matches(scope)
                except Exception:  # noqa: BLE001 — route matching must never fail a request
                    continue
                if match is Match.FULL:
                    session_id = child_scope.get("path_params", {}).get("session_id")
                    best_order = entry.order
                    best_result = (entry.name, entry.template, session_id)
                    break

        # Fast path 3: only check fallback routes (e.g. mounts, {path:path}) if
        # they could beat the current best registration order.
        if best_order is None or self._min_fallback_order < best_order:
            for entry in self._fallback:
                if best_order is not None and entry.order >= best_order:
                    break
                try:
                    match, child_scope = _match_route(entry.route, scope)
                except Exception:  # noqa: BLE001 — route matching must never fail a request
                    continue
                if match is Match.FULL:
                    session_id = child_scope.get("path_params", {}).get("session_id")
                    best_order = entry.order
                    best_result = (entry.name, entry.template, session_id)
                    break

        if best_result is not None:
            return best_result
        return _UNMATCHED_OPERATION, _UNMATCHED_ROUTE_TEMPLATE, None
