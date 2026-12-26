"""A full in-process server on the test database, and a meter for its hot routes.

Works on whichever database the suite runs on. A test module imports the
fixtures it uses: ``hot_client``, ``cold_caches``.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import Engine, event

from omnigent.db.utils import get_or_create_engine
from omnigent.runtime import _globals
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_live_state
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

OWNER = "owner@example.test"
OWNER_HEADERS = {"X-Forwarded-Email": OWNER}
_REPEATS = 5


@pytest.fixture
def cold_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expire hot read caches at once: live requests are seconds apart."""
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0.000001")


def _runner_client(_request: httpx.Request) -> httpx.Response:
    result = {"content": [{"type": "text", "text": "ok"}]}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


@pytest_asyncio.fixture
async def hot_client(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    """A full server on PostgreSQL with auth, policies and a runner that answers."""
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    files = SqlAlchemyFileStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    init_runtime(
        conversation_store=conversations,
        agent_store=agents,
        agent_cache=cache,
        file_store=files,
        artifact_store=artifacts,
    )
    app = create_app(
        agent_store=agents,
        file_store=files,
        conversation_store=conversations,
        artifact_store=artifacts,
        agent_cache=cache,
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        policy_store=SqlAlchemyPolicyStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
    )
    monkeypatch.setattr(_globals, "_policy_store", SqlAlchemyPolicyStore(db_uri))
    runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_client), base_url="http://runner"
    )

    async def _get_runner_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(orchestration, "_get_runner_client", _get_runner_client)
    monkeypatch.setattr(
        "omnigent.server.session_pull_requests.PullRequestRefresher.request",
        lambda _self, _session_id: None,
    )
    transport = httpx.ASGITransport(app=app)
    async with (
        runner,
        httpx.AsyncClient(
            transport=transport, base_url="http://test", headers=OWNER_HEADERS
        ) as http,
    ):
        yield http


async def create_session(client: httpx.AsyncClient) -> str:
    response = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        headers={**OWNER_HEADERS, "origin": "omnigent://internal"},
    )
    assert response.status_code == 201, response.text
    return response.json()["session_id"]


@dataclass
class Cost:
    """What one request costs, averaged over the repeats."""

    statements: float = 0
    checkouts: float = 0
    cpu_ms: float = 0
    wall_ms: float = 0

    def __str__(self) -> str:
        return (
            f"sql={self.statements:.1f} checkouts={self.checkouts:.1f} "
            f"cpu={self.cpu_ms:.1f}ms wall={self.wall_ms:.1f}ms"
        )


class _Meter:
    def __init__(self) -> None:
        self.statements = 0
        self.checkouts = 0
        self.log: list[str] = []

    def _statement(self, _conn: object, _cursor: object, statement: str, *_args: object) -> None:
        self.statements += 1
        self.log.append(" ".join(statement.split()))

    def _checkout(self, *_args: object) -> None:
        self.checkouts += 1
        if os.environ.get("TRACE_CHECKOUT"):
            import traceback

            frames = [
                f"{f.filename.split('omnigent/')[-1]}:{f.lineno}:{f.name}"
                for f in traceback.extract_stack()
                if "/omnigent/omnigent/" in f.filename and "db/utils" not in f.filename
            ]
            self.log.append("CHECKOUT " + " < ".join(reversed(frames[-5:])))

    async def measure(self, client: httpx.AsyncClient, route: Route) -> Cost:
        """Average the cost of *route* over a few requests, after a first one."""
        sent = 0

        async def _send() -> None:
            nonlocal sent
            sent += 1
            body = route.body(sent) if callable(route.body) else route.body
            response = await client.request(route.method, route.url, json=body)
            assert response.status_code < 300, f"{route.method} {route.url}: {response.text}"
            if isinstance(body, dict) and body.get("jsonrpc"):
                assert "error" not in response.json(), response.text

        await _send()
        # The live-status write runs on a background thread: count each with its request.
        session_live_state.submit("drain", lambda: None).result(timeout=10)
        self.statements = self.checkouts = 0
        self.log.clear()
        cpu, wall = time.process_time(), time.perf_counter()
        for _ in range(_REPEATS):
            await _send()
        session_live_state.submit("drain", lambda: None).result(timeout=10)
        return Cost(
            self.statements / _REPEATS,
            self.checkouts / _REPEATS,
            (time.process_time() - cpu) * 1000 / _REPEATS,
            (time.perf_counter() - wall) * 1000 / _REPEATS,
        )


@dataclass(frozen=True)
class Route:
    """One request to repeat; a callable *body* gets the request's number."""

    method: str
    url: str
    body: dict[str, Any] | Callable[[int], dict[str, Any]] | None = None


async def cap_tool_calls(client: httpx.AsyncClient, session_id: str, limit: int) -> None:
    """Attach the stateful tool-call limit policy to a session."""
    response = await client.post(
        f"/v1/sessions/{session_id}/policies",
        json={
            "name": "cap",
            "type": "python",
            "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
            "factory_params": {"limit": limit},
        },
    )
    assert response.status_code < 300, response.text


def usage_report(cost: float) -> dict[str, Any]:
    return {"type": "external_session_usage", "data": {"cumulative_cost_usd": cost}}


def mcp_call(session_id: str) -> Route:
    return Route(
        "POST",
        f"/v1/sessions/{session_id}/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "sys_os_read", "arguments": {"path": "x"}},
        },
    )


def policy_check(session_id: str) -> Route:
    return Route(
        "POST",
        f"/v1/sessions/{session_id}/policies/evaluate",
        {
            "event": {
                "type": "PHASE_TOOL_CALL",
                "target": "Bash",
                "data": {"name": "Bash", "arguments": {"command": "ls"}},
            }
        },
    )


def hot_routes(session_id: str) -> dict[str, Route]:
    events = f"/v1/sessions/{session_id}/events"
    return {
        "POST events (usage)": Route("POST", events, usage_report(0.5)),
        "POST events (usage growth)": Route("POST", events, lambda n: usage_report(0.5 + n)),
        "POST events (status)": Route(
            "POST", events, {"type": "external_session_status", "data": {"status": "running"}}
        ),
        "GET session": Route("GET", f"/v1/sessions/{session_id}"),
        "POST mcp": mcp_call(session_id),
        "POST policies/evaluate": policy_check(session_id),
        "GET sessions": Route("GET", "/v1/sessions?limit=30&sort_by=updated_at"),
    }


async def measure_routes(
    client: httpx.AsyncClient, db_uri: str, routes: dict[str, Route]
) -> dict[str, tuple[Cost, list[str]]]:
    """Return each route's cost and the statements and checkouts of its requests."""
    meter = _Meter()
    engine = get_or_create_engine(db_uri)
    event.listen(Engine, "before_cursor_execute", meter._statement)
    event.listen(engine, "checkout", meter._checkout)
    try:
        return {
            name: (await meter.measure(client, route), list(meter.log))
            for name, route in routes.items()
        }
    finally:
        event.remove(Engine, "before_cursor_execute", meter._statement)
        event.remove(engine, "checkout", meter._checkout)


def shortened(line: str) -> str:
    return re.sub(r"SELECT .*? FROM", "SELECT .. FROM", line)[:200]
