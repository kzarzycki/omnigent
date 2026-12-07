"""Reproducible seeded-SQLite benchmark for hot ``/v1/sessions*`` HTTP routes.

Measures wall latency, process CPU time, SQL statement count, SQL time, and
``asyncio.to_thread`` hops across the six primary session routes against a
deterministic seeded SQLite database (1 coordinator with 180 sub-agent
descendants, 600 top-level sessions with 30 families and 80 side chats, 40
subscriptions, and 250 conversation items).

Run examples::

    # Full benchmark (10 iterations per scenario):
    uv run --no-sync python dev/benchmarks/omnigent/bench_sessions_routes.py

    # Fast acceptance sanity run with SQL-budget assertions:
    uv run --no-sync python dev/benchmarks/omnigent/bench_sessions_routes.py --quick --check

    # Reproduce "before" numbers against a base commit (e.g. git merge-base HEAD mine):
    #   tmp=$(mktemp -d) && git archive <base-sha> omnigent | tar -x -C "$tmp"
    #   PYTHONPATH="$tmp" uv run --no-sync python dev/benchmarks/omnigent/bench_sessions_routes.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import statistics
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import event

from omnigent.db.compression import encode as compress_encode
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


@dataclass(frozen=True)
class RouteBenchResult:
    """Aggregated measurements for a single route scenario."""

    name: str
    iterations: int
    wall_avg_ms: float
    wall_p50_ms: float
    wall_max_ms: float
    cpu_ms: float
    sql_count: float
    sql_ms: float
    to_thread_count: float


# Upper bounds verified in ``--check`` mode against the seeded corpus.
SQL_BUDGETS: dict[str, float] = {
    "GET /v1/sessions/{coord_id}/subscriptions (40 targets)": 12.0,
    "GET /v1/sessions/{coord_id} (include_items=false, 180 subagents)": 16.0,
    "PATCH /v1/sessions/{coord_id} (title update)": 30.0,
    "PATCH /v1/sessions/{coord_id} (label-only update)": 26.0,
    "POST /v1/sessions/{coord_id}/events (external_session_status idle)": 18.0,
    "POST /v1/sessions/{child_id}/events (external_session_usage leaf)": 40.0,
}


async def _drain_background_tasks() -> None:
    """Wait for route tasks and ordered live-state background writes to settle."""
    from omnigent.server import session_live_state

    current = asyncio.current_task()
    for _ in range(10):
        pending = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=5.0)
        # FIFO barrier on session_live_state's single-worker executor ensures
        # fire-and-forget status/telemetry writes finish before the next window.
        session_live_state.submit("bench-drain", lambda: None).result(timeout=5.0)
        if not [task for task in asyncio.all_tasks() if task is not current and not task.done()]:
            return


def _seed_corpus(db_path: Path, owner: str, other_user: str) -> tuple[str, str]:
    """Seed realistic session trees, families, subscriptions, and items directly in SQLite."""
    now = int(time.time())
    raw_conn = sqlite3.connect(str(db_path))
    cur = raw_conn.cursor()

    cur.execute("SELECT id, agent_id FROM conversations LIMIT 1")
    row = cur.fetchone()
    assert row is not None, "coordinator row must exist before seeding"
    coord_bytes, agent_bytes = row

    sample_inference = compress_encode(
        json.dumps(
            {
                "runtime_config": {},
                "harness": "claude-native",
                "models": [{"id": f"m{i}", "ctx": 200000} for i in range(25)],
            }
        )
    )
    sample_launch_args = compress_encode(
        json.dumps(["--permission-mode", "bypassPermissions", "--model", "opus", "--extra"] * 8)
    )
    sample_usage = compress_encode(
        json.dumps(
            {
                "input_tokens": 125000,
                "output_tokens": 18500,
                "total_tokens": 143500,
                "total_cost_usd": 1.42,
                "policy_cost_usd": 1.42,
                "by_model": {
                    "model-large": {
                        "input_tokens": 100000,
                        "output_tokens": 15000,
                        "total_cost_usd": 1.2,
                    },
                    "model-medium": {
                        "input_tokens": 25000,
                        "output_tokens": 3500,
                        "total_cost_usd": 0.22,
                    },
                },
            }
        )
    )
    sample_prs = compress_encode(
        json.dumps(
            {
                "version": 1,
                "synced": True,
                "entries": [
                    {
                        "url": "https://github.com/example/repo/pull/101",
                        "title": "Perf PR",
                        "state": "OPEN",
                        "relationship": "worked_on",
                        "number": 101,
                        "repo": "example/repo",
                    }
                ],
            }
        )
    )

    # 1) 180 sub-agent descendants under the coordinator (60 depth-1, 120 depth-2, 140 archived).
    sub_ids_bytes: list[bytes] = []
    for index in range(180):
        sid = uuid.uuid4().bytes
        sub_ids_bytes.append(sid)
        parent = coord_bytes if index < 60 else sub_ids_bytes[index % 60]
        archived = 1 if index < 140 else 0
        ts = now - (1000 - index)
        cur.execute(
            """INSERT INTO conversations
               (workspace_id, id, created_at, updated_at, title, parent_conversation_id,
                root_conversation_id, next_position, agent_id, archived)
               VALUES (0, ?, ?, ?, ?, ?, ?, 10, ?, ?)""",
            (sid, ts, ts, f"Worker {index}", parent, coord_bytes, agent_bytes, archived),
        )
        cur.execute(
            """INSERT INTO omnigent_conversation_metadata
               (workspace_id, id, kind, inference_snapshot, terminal_launch_args,
                session_usage, pull_requests)
               VALUES (0, ?, 2, ?, ?, ?, ?)""",
            (sid, sample_inference, sample_launch_args, sample_usage, sample_prs),
        )
        cur.execute(
            "INSERT INTO session_permissions (workspace_id, conversation_id, user_id, level) "
            "VALUES (0, ?, ?, ?)",
            (sid, owner, LEVEL_OWNER),
        )
        for label_idx in range(5):
            cur.execute(
                "INSERT INTO conversation_labels "
                "(workspace_id, conversation_id, key, value, updated_at) VALUES (0, ?, ?, ?, ?)",
                (sid, f"label_{label_idx}", f"val_{label_idx}", ts),
            )

    # 2) 600 top-level sessions (300 active, 300 archived, 80 side chats, 30 families of 3).
    top_ids_bytes: list[bytes] = []
    family_ids = [uuid.uuid4().bytes for _ in range(30)]
    for index in range(600):
        sid = uuid.uuid4().bytes
        top_ids_bytes.append(sid)
        archived = 1 if index < 300 else 0
        ts = now - (600 - index) * 10
        family_id = family_ids[index % 30] if 450 <= index < 540 else None
        cur.execute(
            """INSERT INTO conversations
               (workspace_id, id, created_at, updated_at, title, parent_conversation_id,
                root_conversation_id, next_position, agent_id, archived)
               VALUES (0, ?, ?, ?, ?, NULL, ?, 5, ?, ?)""",
            (sid, ts, ts, f"Session {index}", sid, agent_bytes, archived),
        )
        cur.execute(
            """INSERT INTO omnigent_conversation_metadata
               (workspace_id, id, kind, family_id, inference_snapshot, terminal_launch_args,
                session_usage, pull_requests)
               VALUES (0, ?, 1, ?, ?, ?, ?, ?)""",
            (sid, family_id, sample_inference, sample_launch_args, sample_usage, sample_prs),
        )
        cur.execute(
            "INSERT INTO session_permissions (workspace_id, conversation_id, user_id, level) "
            "VALUES (0, ?, ?, ?)",
            (sid, owner, LEVEL_OWNER),
        )
        if index % 5 == 0:
            cur.execute(
                "INSERT INTO session_permissions (workspace_id, conversation_id, user_id, level) "
                "VALUES (0, ?, ?, ?)",
                (sid, other_user, 1),
            )
        if index >= 520:
            cur.execute(
                "INSERT INTO conversation_labels "
                "(workspace_id, conversation_id, key, value, updated_at) VALUES (0, ?, ?, '1', ?)",
                (sid, SIDE_CHAT_LABEL_KEY, ts),
            )
        for label_idx in range(4):
            cur.execute(
                "INSERT INTO conversation_labels "
                "(workspace_id, conversation_id, key, value, updated_at) VALUES (0, ?, ?, ?, ?)",
                (sid, f"tag_{label_idx}", f"v_{label_idx}", ts),
            )

    # 3) 40 subscriptions on the coordinator (20 sub-agent targets, 20 top-level targets).
    for index in range(40):
        target = sub_ids_bytes[index] if index < 20 else top_ids_bytes[400 + index]
        cur.execute(
            "INSERT INTO session_subscriptions "
            "(workspace_id, subscriber_id, target_id, quiet_seconds) VALUES (0, ?, ?, ?)",
            (coord_bytes, target, 60 if index % 2 == 0 else None),
        )

    # 4) 250 conversation items (~4 KB payload each) on the coordinator.
    item_payload = json.dumps(
        {
            "role": "assistant",
            "agent": "bench_agent",
            "content": [
                {
                    "type": "output_text",
                    "text": "Detailed analysis of the server performance profile. " * 60,
                }
            ],
        }
    )
    for pos in range(250):
        item_id = uuid.uuid4().bytes
        cur.execute(
            """INSERT INTO conversation_items
               (workspace_id, conversation_id, id, response_id, created_at, status, position,
                type, data, search_text)
               VALUES (0, ?, ?, ?, ?, 1, ?, 1, ?, ?)""",
            (
                coord_bytes,
                item_id,
                f"resp_{pos}",
                now - 250 + pos,
                pos,
                item_payload,
                "detailed analysis " * 10,
            ),
        )
    cur.execute("UPDATE conversations SET next_position = 250 WHERE id = ?", (coord_bytes,))
    cur.execute(
        """UPDATE omnigent_conversation_metadata
           SET family_id = ?, inference_snapshot = ?, terminal_launch_args = ?,
               session_usage = ?, pull_requests = ?
           WHERE id = ?""",
        (
            family_ids[0],
            sample_inference,
            sample_launch_args,
            sample_usage,
            sample_prs,
            coord_bytes,
        ),
    )
    raw_conn.commit()
    raw_conn.close()
    return coord_bytes.hex(), sub_ids_bytes[0].hex()


async def run_benchmark(*, iterations: int = 10) -> list[RouteBenchResult]:
    """Run all six ``/v1/sessions*`` route benchmarks and return per-scenario metrics."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "bench_sessions.db"
        db_uri = f"sqlite:///{db_path}"
        artifact_store = LocalArtifactStore(str(Path(tmpdir) / "artifacts"))
        conv_store = SqlAlchemyConversationStore(db_uri)
        perm_store = SqlAlchemyPermissionStore(db_uri)
        agent_store = SqlAlchemyAgentStore(db_uri)
        owner = "owner@example.test"
        other_user = "collab@example.test"
        perm_store.ensure_user(owner)
        perm_store.ensure_user(other_user)
        agent = agent_store.create(
            agent_id=uuid.uuid4().hex,
            name="bench_agent",
            bundle_location="unused",
        )
        coord = conv_store.create_conversation(agent_id=agent.id, title="Hot Coordinator")
        perm_store.grant(owner, coord.id, LEVEL_OWNER)
        coord_id, child_id = _seed_corpus(db_path, owner, other_user)

        app = create_app(
            agent_store=agent_store,
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=conv_store,
            artifact_store=artifact_store,
            agent_cache=AgentCache(
                artifact_store=artifact_store, cache_dir=Path(tmpdir) / "cache"
            ),
            comment_store=SqlAlchemyCommentStore(db_uri),
            permission_store=perm_store,
            auth_provider=UnifiedAuthProvider(
                source="header",
                local_single_user=False,
                header_name="X-Forwarded-Email",
                header_strip_prefix="",
            ),
        )
        headers = {"X-Forwarded-Email": owner}

        engine = conv_store._conv_engine
        sql_log: list[float] = []
        t_start_map: dict[int, float] = {}

        def _before_exec(
            _conn: Any, _cursor: Any, _stmt: str, _params: Any, ctx: Any, _many: bool
        ) -> None:
            t_start_map[id(ctx)] = time.perf_counter()

        def _after_exec(
            _conn: Any, _cursor: Any, _stmt: str, _params: Any, ctx: Any, _many: bool
        ) -> None:
            dt_ms = (time.perf_counter() - t_start_map.pop(id(ctx), time.perf_counter())) * 1000.0
            sql_log.append(dt_ms)

        event.listen(engine, "before_cursor_execute", _before_exec)
        event.listen(engine, "after_cursor_execute", _after_exec)

        orig_to_thread = asyncio.to_thread
        to_thread_count = 0

        async def _counting_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
            nonlocal to_thread_count
            to_thread_count += 1
            return await orig_to_thread(func, *args, **kwargs)

        results: list[RouteBenchResult] = []
        usage_counter = [100]

        def _next_usage_payload() -> dict[str, Any]:
            usage_counter[0] += 1
            step = usage_counter[0]
            return {
                "type": "external_session_usage",
                "data": {
                    "context_tokens": 50000 + step,
                    "context_window": 200000,
                    "cumulative_input_tokens": 100000 + step * 500,
                    "cumulative_output_tokens": 20000 + step * 100,
                    "cumulative_cost_usd": 1.50 + step * 0.01,
                    "model": "model-medium",
                },
            }

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:

                async def _measure(
                    name: str, coro_fn: Callable[[], Awaitable[httpx.Response]]
                ) -> None:
                    nonlocal to_thread_count
                    warmup = await coro_fn()
                    assert warmup.status_code in (200, 202), (
                        name,
                        warmup.status_code,
                        warmup.text[:200],
                    )
                    await _drain_background_tasks()
                    sql_log.clear()
                    to_thread_count = 0
                    wall_times: list[float] = []
                    asyncio.to_thread = _counting_to_thread  # type: ignore[assignment]
                    cpu0 = time.process_time()
                    try:
                        for _ in range(iterations):
                            t0 = time.perf_counter()
                            resp = await coro_fn()
                            assert resp.status_code in (200, 202), (
                                name,
                                resp.status_code,
                                resp.text[:200],
                            )
                            wall_times.append((time.perf_counter() - t0) * 1000.0)
                            await _drain_background_tasks()
                    finally:
                        asyncio.to_thread = orig_to_thread  # type: ignore[assignment]
                    cpu_ms = (time.process_time() - cpu0) * 1000.0 / iterations
                    results.append(
                        RouteBenchResult(
                            name=name,
                            iterations=iterations,
                            wall_avg_ms=round(statistics.mean(wall_times), 2),
                            wall_p50_ms=round(statistics.median(wall_times), 2),
                            wall_max_ms=round(max(wall_times), 2),
                            cpu_ms=round(cpu_ms, 2),
                            sql_count=round(len(sql_log) / iterations, 1),
                            sql_ms=round(sum(sql_log) / iterations, 2),
                            to_thread_count=round(to_thread_count / iterations, 1),
                        )
                    )

                await _measure(
                    "GET /v1/sessions (sidebar limit=50, expand_families=true)",
                    lambda: client.get(
                        "/v1/sessions",
                        params={
                            "limit": 50,
                            "visibility": "all",
                            "sort_by": "updated_at",
                            "order": "desc",
                            "expand_families": "true",
                        },
                        headers=headers,
                    ),
                )
                await _measure(
                    "GET /v1/sessions (agent list limit=100, visibility=mine)",
                    lambda: client.get(
                        "/v1/sessions",
                        params={"limit": 100, "visibility": "mine", "include_archived": "true"},
                        headers=headers,
                    ),
                )
                await _measure(
                    "GET /v1/sessions/{coord_id} (default include_items=true, 180 subagents)",
                    lambda: client.get(f"/v1/sessions/{coord_id}", headers=headers),
                )
                await _measure(
                    "GET /v1/sessions/{coord_id} (include_items=false, 180 subagents)",
                    lambda: client.get(
                        f"/v1/sessions/{coord_id}",
                        params={"include_items": "false"},
                        headers=headers,
                    ),
                )
                await _measure(
                    "GET /v1/sessions/{child_id} (leaf include_items=false, 180-node tree)",
                    lambda: client.get(
                        f"/v1/sessions/{child_id}",
                        params={"include_items": "false"},
                        headers=headers,
                    ),
                )
                await _measure(
                    "PATCH /v1/sessions/{coord_id} (title update)",
                    lambda: client.patch(
                        f"/v1/sessions/{coord_id}",
                        json={"title": "Hot Coordinator Updated"},
                        headers=headers,
                    ),
                )
                await _measure(
                    "PATCH /v1/sessions/{coord_id} (label-only update)",
                    lambda: client.patch(
                        f"/v1/sessions/{coord_id}",
                        json={"labels": {"status.line": "active"}},
                        headers=headers,
                    ),
                )
                await _measure(
                    "GET /v1/sessions/{coord_id}/subscriptions (40 targets)",
                    lambda: client.get(f"/v1/sessions/{coord_id}/subscriptions", headers=headers),
                )
                await _measure(
                    "GET /v1/sessions/{coord_id}/items (limit=100)",
                    lambda: client.get(
                        f"/v1/sessions/{coord_id}/items",
                        params={"limit": 100},
                        headers=headers,
                    ),
                )
                await _measure(
                    "POST /v1/sessions/{coord_id}/events (external_output_text_delta)",
                    lambda: client.post(
                        f"/v1/sessions/{coord_id}/events",
                        json={"type": "external_output_text_delta", "data": {"delta": "hello"}},
                        headers=headers,
                    ),
                )
                await _measure(
                    "POST /v1/sessions/{coord_id}/events (external_conversation_item)",
                    lambda: client.post(
                        f"/v1/sessions/{coord_id}/events",
                        json={
                            "type": "external_conversation_item",
                            "data": {
                                "item_type": "message",
                                "item_data": {
                                    "role": "assistant",
                                    "agent": "bench_agent",
                                    "content": [{"type": "output_text", "text": "hello " * 100}],
                                },
                                "source_id": f"src_{uuid.uuid4().hex}",
                            },
                        },
                        headers=headers,
                    ),
                )
                await _measure(
                    "POST /v1/sessions/{coord_id}/events (external_session_status idle)",
                    lambda: client.post(
                        f"/v1/sessions/{coord_id}/events",
                        json={
                            "type": "external_session_status",
                            "data": {"status": "idle", "turn_completed": True},
                        },
                        headers=headers,
                    ),
                )
                await _measure(
                    "POST /v1/sessions/{coord_id}/events (external_session_usage root)",
                    lambda: client.post(
                        f"/v1/sessions/{coord_id}/events",
                        json=_next_usage_payload(),
                        headers=headers,
                    ),
                )
                await _measure(
                    "POST /v1/sessions/{child_id}/events (external_session_usage leaf)",
                    lambda: client.post(
                        f"/v1/sessions/{child_id}/events",
                        json=_next_usage_payload(),
                        headers=headers,
                    ),
                )
        finally:
            event.remove(engine, "before_cursor_execute", _before_exec)
            event.remove(engine, "after_cursor_execute", _after_exec)

        return results


def _print_table(results: list[RouteBenchResult]) -> None:
    print(
        f"{'Scenario':<70} {'Wall(ms)':>8} {'p50(ms)':>8} {'CPU(ms)':>8} "
        f"{'SQL':>6} {'SQL(ms)':>8} {'Thread':>7}"
    )
    print("-" * 121)
    for row in results:
        print(
            f"{row.name:<70} {row.wall_avg_ms:>8.2f} {row.wall_p50_ms:>8.2f} "
            f"{row.cpu_ms:>8.2f} {row.sql_count:>6.1f} {row.sql_ms:>8.2f} "
            f"{row.to_thread_count:>7.1f}"
        )


def _check_budgets(results: list[RouteBenchResult]) -> list[str]:
    by_name = {row.name: row for row in results}
    failures: list[str] = []
    for name, max_sql in SQL_BUDGETS.items():
        row = by_name.get(name)
        if row is None:
            failures.append(f"missing scenario: {name}")
        elif row.sql_count > max_sql:
            failures.append(f"{name}: sql_count={row.sql_count:.1f} exceeded budget {max_sql:.1f}")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--iterations",
        type=int,
        default=10,
        help="Measured iterations per scenario (default: 10).",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Use 3 iterations per scenario for fast sanity checks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print JSON results instead of a formatted table.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Exit non-zero if any SQL-count budget is exceeded.",
    )
    args = parser.parse_args(argv)
    iterations = 3 if args.quick else args.iterations

    results = asyncio.run(run_benchmark(iterations=iterations))
    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        _print_table(results)

    if args.check:
        failures = _check_budgets(results)
        if failures:
            for failure in failures:
                print(f"BUDGET FAILURE: {failure}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
