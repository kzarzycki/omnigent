"""The hot session routes and ``bulk_read`` on a real PostgreSQL.

Skipped unless ``OMNIGENT_TEST_DB_URI`` points at PostgreSQL, as CI's
``stores-postgres`` lane does. Locally::

    OMNIGENT_TEST_DB_URI=postgresql+psycopg://postgres@localhost:5432/omnigent_root \
        pytest tests/db/test_bulk_read_postgres.py -s

``-s`` prints SQL statements, pool checkouts, CPU and wall time per route.
"""

from __future__ import annotations

import dataclasses
import os
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import Engine, event

from omnigent.db.db_models import SqlConversationLabel, SqlConversationMetadata
from omnigent.db.utils import get_or_create_engine, shared_read_scope
from omnigent.runtime import _globals
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes._sessions import orchestration
from omnigent.session_import import IMPORT_SOURCE_LABEL_KEY
from omnigent.session_recovery import RECOVERY_LABEL_PREFIX
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import FORK_SOURCE_LABEL_KEY
from omnigent.stores.conversation_store import sqlalchemy_store as conversation_store_module
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle

_OWNER = "owner@example.test"
_HEADERS = {"X-Forwarded-Email": _OWNER}
_LISTED_SESSIONS = 30
_REPEATS = 5


@pytest.fixture(autouse=True)
def postgres_only(db_uri: str) -> None:
    if not db_uri.startswith("postgresql"):
        pytest.skip("needs OMNIGENT_TEST_DB_URI=postgresql+psycopg://...")


@pytest.fixture(autouse=True)
def cold_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expire hot read caches at once: live requests are seconds apart."""
    monkeypatch.setenv("OMNIGENT_HOT_READ_CACHE_TTL_S", "0.000001")


def _runner_client(_request: httpx.Request) -> httpx.Response:
    result = {"content": [{"type": "text", "text": "ok"}]}
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


@pytest_asyncio.fixture
async def client(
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
        httpx.AsyncClient(transport=transport, base_url="http://test", headers=_HEADERS) as http,
    ):
        yield http


async def _create_session(client: httpx.AsyncClient) -> str:
    response = await post_session_bundle(
        client.post,
        "/v1/sessions",
        build_agent_bundle(name="hello_world"),
        headers={**_HEADERS, "origin": "omnigent://internal"},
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

    async def measure(
        self, client: httpx.AsyncClient, method: str, url: str, body: Any = None
    ) -> Cost:
        async def _send() -> None:
            response = await client.request(method, url, json=body)
            assert response.status_code < 300, f"{method} {url}: {response.text}"
            if isinstance(body, dict) and body.get("jsonrpc"):
                assert "error" not in response.json(), response.text

        await _send()
        self.statements = self.checkouts = 0
        self.log.clear()
        cpu, wall = time.process_time(), time.perf_counter()
        for _ in range(_REPEATS):
            await _send()
        return Cost(
            self.statements / _REPEATS,
            self.checkouts / _REPEATS,
            (time.process_time() - cpu) * 1000 / _REPEATS,
            (time.perf_counter() - wall) * 1000 / _REPEATS,
        )


# Per request on unmodified ``mine`` (same test, same machine): SQL statements and
# pool checkouts. The budgets are what this branch needs; neither may grow.
_BEFORE = {
    "POST events (usage)": (7.0, 4.0),
    "POST events (status)": (6.6, 2.4),
    "GET session": (9.0, 1.0),
    "POST mcp": (17.0, 7.0),
    "POST policies/evaluate": (11.0, 4.0),
    "GET sessions": (10.0, 1.0),
}
_BUDGET = {
    "POST events (usage)": (5.0, 4.0),
    # The live-status write runs on a background thread, so it lands in or out
    # of the measured window.
    "POST events (status)": (3.0, 3.0),
    "GET session": (6.0, 1.0),
    "POST mcp": (9.0, 5.0),
    "POST policies/evaluate": (7.0, 4.0),
    "GET sessions": (8.0, 1.0),
}


def test_one_statement_read_matches_the_orm_and_sqlite(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NULLs, compressed text, UUIDs, labels and absent rows read the same every way."""
    full, bare, orphan = (uuid.UUID(int=n).hex for n in (1, 2, 3))

    def _seed(store: SqlAlchemyConversationStore) -> None:
        store.create_conversation(
            conversation_id=full, title="full", agent_id=uuid.UUID(int=9).hex
        )
        store.create_conversation(conversation_id=bare)
        store.create_conversation(conversation_id=orphan)
        store.set_labels(full, {"team": "core", "empty": ""})
        store.set_host_id(full, uuid.UUID(int=7).hex, workspace="/tmp/work", git_branch="main")
        with store._session("seed_blobs") as session:
            hidden = SqlConversationLabel(
                workspace_id=0,
                conversation_id=full,
                key=f"{RECOVERY_LABEL_PREFIX}hidden",
                value="1",
                updated_at=0,
            )
            session.add(hidden)
            meta = session.get(SqlConversationMetadata, (0, full))
            meta.inference_snapshot = '{"models": ["' + "m" * 500 + '"]}'
            meta.terminal_launch_args = '["--flag"]'
            meta.session_usage = '{"input_tokens": 3, "by_model": {"m": {"input_tokens": 3}}}'
            meta.pull_requests = '{"prs": [], "synced_at": 1.0}'
        with store._session("drop_metadata") as session:
            session.delete(session.get(SqlConversationMetadata, (0, orphan)))

    def _read(store: SqlAlchemyConversationStore) -> dict[str, dict[str, Any]]:
        documents: dict[str, str | None] = {}
        missing = uuid.UUID(int=4).hex
        found = store.get_conversations(
            [full, bare, orphan, missing], pull_request_documents=documents
        )
        assert found == {
            cid: store.get_conversation(cid, use_cache=False) for cid in (full, bare, orphan)
        }
        assert store.get_conversation(missing) is None
        assert store.get_conversations([]) == {}
        assert documents[full] == '{"prs": [], "synced_at": 1.0}'
        assert documents[bare] is None and orphan not in documents
        return {
            cid: {
                key: value
                for key, value in dataclasses.asdict(conv).items()
                if key not in ("created_at", "updated_at")
            }
            for cid, conv in found.items()
        }

    postgres = SqlAlchemyConversationStore(db_uri)
    _seed(postgres)
    joined = _read(postgres)
    assert joined[full]["labels"] == {"team": "core", "empty": ""}
    assert joined[orphan]["labels"] == {} and joined[bare]["terminal_launch_args"] is None

    with monkeypatch.context() as patch:
        patch.setattr(conversation_store_module, "reads_in_one_statement", lambda _session: False)
        assert _read(postgres) == joined

    sqlite = SqlAlchemyConversationStore(f"sqlite:///{tmp_path}/parity.db")
    _seed(sqlite)
    assert _read(sqlite) == joined


def test_one_statement_connectivity_matches_the_two_statement_read(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    forked, imported, plain = (store.create_conversation().id for _ in range(3))
    store.set_labels(forked, {FORK_SOURCE_LABEL_KEY: "x", "team": "core"})
    store.set_labels(imported, {IMPORT_SOURCE_LABEL_KEY: "y"})
    ids = [forked, imported, plain, uuid.UUID(int=4).hex]

    joined = store.get_session_connectivity(ids, use_cache=False)
    assert [(c.needs_workspace, c.imported) for c in (joined[i] for i in ids[:3])] == [
        (True, False),
        (False, True),
        (False, False),
    ]
    assert ids[3] not in joined
    monkeypatch.setattr(conversation_store_module, "reads_in_one_statement", lambda _s: False)
    assert store.get_session_connectivity(ids, use_cache=False) == joined


def test_a_shared_read_scope_sees_what_other_writers_commit(db_uri: str) -> None:
    """Policy reads must not be served from an identity map or an older snapshot."""
    store = SqlAlchemyConversationStore(db_uri)
    sid = store.create_conversation().id

    def _write() -> None:
        store.set_labels(sid, {"gate": "closed"})
        store.set_session_usage(sid, {"total_cost_usd": 9.0})

    with shared_read_scope():
        before = store.get_conversation(sid, use_cache=False)
        assert before is not None and before.labels == {}
        writer = threading.Thread(target=_write)
        writer.start()
        writer.join()
        after = store.get_conversation(sid, use_cache=False)
        assert after is not None
        assert after.labels == {"gate": "closed"}
        assert after.session_usage == {"total_cost_usd": 9.0}
        assert store.get_conversations([sid])[sid].labels == {"gate": "closed"}


@pytest.mark.asyncio
async def test_hot_routes_cost(
    client: httpx.AsyncClient, db_uri: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = [await _create_session(client) for _ in range(_LISTED_SESSIONS)]
    conversations = SqlAlchemyConversationStore(db_uri)
    for sid in ids:
        conversations.set_labels(sid, {"team": "core", "omni_project": "bench"})
    target = ids[0]
    response = await client.post(
        f"/v1/sessions/{target}/policies",
        json={
            "name": "cap",
            "type": "python",
            "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
            "factory_params": {"limit": 1000000},
        },
    )
    assert response.status_code < 300, response.text
    events = f"/v1/sessions/{target}/events"
    routes: dict[str, tuple[str, str, Any]] = {
        "POST events (usage)": (
            "POST",
            events,
            {"type": "external_session_usage", "data": {"cumulative_cost_usd": 0.5}},
        ),
        "POST events (status)": (
            "POST",
            events,
            {"type": "external_session_status", "data": {"status": "running"}},
        ),
        "GET session": ("GET", f"/v1/sessions/{target}", None),
        "POST mcp": (
            "POST",
            f"/v1/sessions/{target}/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "sys_os_read", "arguments": {"path": "x"}},
            },
        ),
        "POST policies/evaluate": (
            "POST",
            f"/v1/sessions/{target}/policies/evaluate",
            {
                "event": {
                    "type": "PHASE_TOOL_CALL",
                    "target": "Bash",
                    "data": {"name": "Bash", "arguments": {"command": "ls"}},
                }
            },
        ),
        "GET sessions": ("GET", "/v1/sessions?limit=30&sort_by=updated_at", None),
    }
    meter = _Meter()
    event.listen(Engine, "before_cursor_execute", meter._statement)
    engine = get_or_create_engine(db_uri)
    event.listen(engine, "checkout", meter._checkout)
    try:
        costs: dict[str, Cost] = {}
        for name, (method, url, body) in routes.items():
            costs[name] = await meter.measure(client, method, url, body)
            if os.environ.get("TRACE_SQL"):
                with capsys.disabled():
                    for line in meter.log[: int(costs[name].statements + costs[name].checkouts)]:
                        print(
                            "\n    " + re.sub(r"SELECT .*? FROM", "SELECT .. FROM", line)[:200],
                            end="",
                        )
            sql, checkouts = _BEFORE[name]
            with capsys.disabled():
                print(
                    f"\n{name:26s} {costs[name]}  (mine: sql={sql} checkouts={checkouts})", end=""
                )
    finally:
        event.remove(Engine, "before_cursor_execute", meter._statement)
        event.remove(engine, "checkout", meter._checkout)
    for name, (statements, checkouts) in _BUDGET.items():
        assert costs[name].statements <= statements, f"{name}: {costs[name]}"
        assert costs[name].checkouts <= checkouts, f"{name}: {costs[name]}"
