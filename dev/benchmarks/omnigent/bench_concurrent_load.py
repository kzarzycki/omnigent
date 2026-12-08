"""Reproducible concurrent uvicorn load, event-loop lag, and stack-sampler benchmark.

Spawns a real ``uvicorn`` server subprocess (isolated GIL and process CPU) backed
by the deterministic seeded SQLite corpus from :mod:`bench_sessions_routes`,
connects active ``WS /v1/sessions/updates`` and ``WS /v1/runners/{id}/tunnel``
clients, and drives mixed HTTP traffic at configurable RPS multipliers
(``1x``, ``5x``, ``10x``).

Run examples::

    # 1x baseline concurrency (20 updates WS + 35 tunnels, ~12 req/s):
    uv run --no-sync python dev/benchmarks/omnigent/bench_concurrent_load.py --valid-bundle

    # 5x concurrency (60 updates WS + 60 tunnels, ~60 req/s) with threshold checks:
    uv run --no-sync python dev/benchmarks/omnigent/bench_concurrent_load.py \\
        --valid-bundle --scale 5.0 --update-ws 60 --tunnel-ws 60 --duration 12 --check

    # 10x concurrency (200 updates WS + 120 tunnels, ~120 req/s) with stack sampling:
    uv run --no-sync python dev/benchmarks/omnigent/bench_concurrent_load.py \\
        --valid-bundle --scale 10.0 --update-ws 200 --tunnel-ws 120 --duration 15
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import resource
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.util.stack_sampler import sample_stacks
from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs

_REPO_ROOT = str(Path(__file__).resolve().parents[3])

OWNER = "owner@example.test"
OTHER_USER = "collab@example.test"


def _make_valid_bundle() -> bytes:
    buf = io.BytesIO()
    yaml_bytes = b"""spec_version: 1
name: bench_agent
description: Benchmark agent
executor:
  type: omnigent
  model: claude-sonnet-4-5
  config:
    harness: claude-native
"""
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(yaml_bytes)
        tf.addfile(info, io.BytesIO(yaml_bytes))
    return buf.getvalue()


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((pct / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def _run_server(
    *,
    port: int,
    meta_file: str,
    use_valid_bundle: bool,
) -> None:
    if _REPO_ROOT not in sys.path:
        sys.path.insert(0, _REPO_ROOT)
    from dev.benchmarks.omnigent.bench_sessions_routes import _seed_corpus

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "bench.db"
        db_uri = f"sqlite:///{db_path}"
        artifact_store = LocalArtifactStore(str(Path(tmpdir) / "artifacts"))
        conv_store = SqlAlchemyConversationStore(db_uri)
        perm_store = SqlAlchemyPermissionStore(db_uri)
        agent_store = SqlAlchemyAgentStore(db_uri)
        perm_store.ensure_user(OWNER)
        perm_store.ensure_user(OTHER_USER)

        agent_id = uuid.uuid4().hex
        if use_valid_bundle:
            bundle_location = f"{agent_id}/bundle.tar.gz"
            artifact_store.put(bundle_location, _make_valid_bundle())
        else:
            bundle_location = "unused"

        agent = agent_store.create(
            agent_id=agent_id,
            name="bench_agent",
            bundle_location=bundle_location,
        )
        coord = conv_store.create_conversation(agent_id=agent.id, title="Hot Coordinator")
        perm_store.grant(OWNER, coord.id, LEVEL_OWNER)
        coord_id, child_id = _seed_corpus(db_path, OWNER, OTHER_USER)

        page = conv_store.list_conversations(limit=40, sort_by="updated_at", order="desc")
        watch_ids = [c.id for c in page.data]
        if coord_id not in watch_ids:
            watch_ids = [coord_id, *watch_ids[:39]]

        file_store = SqlAlchemyFileStore(db_uri)
        comment_store = SqlAlchemyCommentStore(db_uri)
        agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=Path(tmpdir) / "cache")
        if use_valid_bundle:
            loaded = agent_cache.load_spec(agent.id, agent.bundle_location)
            assert loaded.name == "bench_agent"

        from omnigent import runtime as omnigent_runtime

        omnigent_runtime.init(
            conversation_store=conv_store,
            agent_store=agent_store,
            agent_cache=agent_cache,
            file_store=file_store,
            artifact_store=artifact_store,
            comment_store=comment_store,
        )

        app = create_app(
            agent_store=agent_store,
            file_store=file_store,
            conversation_store=conv_store,
            artifact_store=artifact_store,
            agent_cache=agent_cache,
            comment_store=comment_store,
            permission_store=perm_store,
            auth_provider=UnifiedAuthProvider(
                source="header",
                local_single_user=False,
                header_name="X-Forwarded-Email",
                header_strip_prefix="",
            ),
        )

        lag_samples_ms: list[float] = []
        lag_recording: dict[str, Any] = {"active": False, "task": None}
        cpu_snapshot: dict[str, float] = {}
        server_latencies: dict[str, list[float]] = defaultdict(list)
        server_all_latencies: list[float] = []

        async def _lag_probe() -> None:
            interval = 0.020
            while True:
                t0 = time.perf_counter()
                await asyncio.sleep(interval)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if lag_recording["active"]:
                    lag_samples_ms.append(max(0.0, dt_ms - interval * 1000.0))

        from fastapi import APIRouter

        bench_router = APIRouter()

        @bench_router.post("/_bench/start")
        async def _bench_start() -> dict[str, Any]:
            if lag_recording["task"] is None:
                lag_recording["task"] = asyncio.create_task(_lag_probe())
            lag_samples_ms.clear()
            server_latencies.clear()
            server_all_latencies.clear()
            lag_recording["active"] = True
            ru = resource.getrusage(resource.RUSAGE_SELF)
            cpu_snapshot["wall0"] = time.perf_counter()
            cpu_snapshot["proc0"] = ru.ru_utime + ru.ru_stime
            cpu_snapshot["main0"] = time.clock_gettime(time.CLOCK_THREAD_CPUTIME_ID)
            return {"ok": True}

        @bench_router.post("/_bench/sample")
        async def _bench_sample(
            duration_s: float = 6.0, interval_ms: float = 5.0
        ) -> dict[str, Any]:
            report = await asyncio.to_thread(
                sample_stacks, duration_s, interval_s=interval_ms / 1000.0
            )
            return {"report": report}

        @bench_router.post("/_bench/stop")
        async def _bench_stop() -> dict[str, Any]:
            lag_recording["active"] = False
            ru = resource.getrusage(resource.RUSAGE_SELF)
            wall_dt = max(1e-6, time.perf_counter() - cpu_snapshot["wall0"])
            proc_dt = (ru.ru_utime + ru.ru_stime) - cpu_snapshot["proc0"]
            main_dt = time.clock_gettime(time.CLOCK_THREAD_CPUTIME_ID) - cpu_snapshot["main0"]
            worker_dt = max(0.0, proc_dt - main_dt)
            lags = list(lag_samples_ms)
            srv_routes = {
                name: {
                    "count": len(vals),
                    "p50_ms": round(_percentile(vals, 50), 2),
                    "p90_ms": round(_percentile(vals, 90), 2),
                    "p95_ms": round(_percentile(vals, 95), 2),
                    "p99_ms": round(_percentile(vals, 99), 2),
                    "max_ms": round(max(vals), 2),
                }
                for name, vals in server_latencies.items()
                if vals
            }
            return {
                "wall_s": round(wall_dt, 3),
                "total_cpu_pct": round((proc_dt / wall_dt) * 100.0, 1),
                "main_thread_cpu_pct": round((main_dt / wall_dt) * 100.0, 1),
                "worker_threads_cpu_pct": round((worker_dt / wall_dt) * 100.0, 1),
                "lag_count": len(lags),
                "lag_p50_ms": round(_percentile(lags, 50), 2),
                "lag_p95_ms": round(_percentile(lags, 95), 2),
                "lag_p99_ms": round(_percentile(lags, 99), 2),
                "lag_max_ms": round(max(lags) if lags else 0.0, 2),
                "server_overall_latency_ms": {
                    "p50": round(_percentile(server_all_latencies, 50), 2),
                    "p90": round(_percentile(server_all_latencies, 90), 2),
                    "p95": round(_percentile(server_all_latencies, 95), 2),
                    "p99": round(_percentile(server_all_latencies, 99), 2),
                },
                "server_routes": srv_routes,
            }

        app.router.routes[0:0] = bench_router.routes

        # Lightweight outer ASGI wrapper recording exact server-side handling time
        # (matching Prometheus http_request_duration_seconds) per benchmark workload.
        class _BenchTimingMiddleware:
            def __init__(self, inner: Any) -> None:
                self._inner = inner

            async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
                if scope.get("type") != "http" or not lag_recording["active"]:
                    await self._inner(scope, receive, send)
                    return
                label: str | None = None
                for k, v in scope.get("headers") or ():
                    if k == b"x-bench-route":
                        label = v.decode("latin-1")
                        break
                if label is None:
                    await self._inner(scope, receive, send)
                    return
                t0 = time.perf_counter()
                try:
                    await self._inner(scope, receive, send)
                finally:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    server_latencies[label].append(dt_ms)
                    server_all_latencies.append(dt_ms)

        Path(meta_file).write_text(
            json.dumps(
                {
                    "coord_id": coord_id,
                    "child_id": child_id,
                    "watch_ids": watch_ids,
                }
            ),
            encoding="utf-8",
        )

        config = uvicorn.Config(
            _BenchTimingMiddleware(app),
            host="127.0.0.1",
            port=port,
            loop="uvloop",
            http="httptools",
            log_level="warning",
            access_log=False,
            **uvicorn_tunnel_kwargs(),
        )
        uvicorn.Server(config).run()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_async(coro: Any) -> Any:
    try:
        import uvloop

        return uvloop.run(coro)
    except ImportError:
        return asyncio.run(coro)


async def _run_ws_swarm(
    *,
    port: int,
    watch_ids: list[str],
    num_update_ws: int,
    num_tunnel_ws: int,
    ready_file: str,
    stats_file: str,
) -> None:
    ws_base = f"ws://127.0.0.1:{port}"
    headers = {"X-Forwarded-Email": OWNER}
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    ws_frames_rx: Counter[str] = Counter()

    async def _updates_ws_worker(idx: int) -> None:
        await asyncio.sleep((idx / max(1, num_update_ws)) * 3.8)
        uri = f"{ws_base}/v1/sessions/updates"
        try:
            async with websockets.connect(
                uri,
                additional_headers=headers,
                open_timeout=20,
                ping_interval=None,
            ) as ws:
                await ws.send(json.dumps({"type": "watch", "session_ids": watch_ids}))
                while not stop_event.is_set():
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        data = json.loads(msg)
                        ws_frames_rx[f"updates:{data.get('type', '?')}"] += 1
                    except TimeoutError:
                        continue
        except Exception as exc:  # noqa: BLE001 — record all WS disconnect errors
            ws_frames_rx[f"updates_err:{type(exc).__name__}"] += 1

    async def _tunnel_ws_worker(idx: int) -> None:
        await asyncio.sleep((idx / max(1, num_tunnel_ws)) * 1.5)
        runner_id = f"bench-runner-{idx}"
        uri = f"{ws_base}/v1/runners/{runner_id}/tunnel"
        try:
            async with websockets.connect(
                uri,
                additional_headers=headers,
                open_timeout=20,
                ping_interval=None,
            ) as ws:
                while not stop_event.is_set():
                    try:
                        msg = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        data = json.loads(msg)
                        ftype = data.get("type", "?")
                        ws_frames_rx[f"tunnel:{ftype}"] += 1
                        if ftype == "ping":
                            await ws.send(json.dumps({"type": "pong", "ts": data.get("ts", 0)}))
                    except TimeoutError:
                        continue
        except Exception as exc:  # noqa: BLE001 — record all tunnel errors
            ws_frames_rx[f"tunnel_err:{type(exc).__name__}"] += 1

    tasks = [asyncio.create_task(_updates_ws_worker(i)) for i in range(num_update_ws)]
    tasks.extend(asyncio.create_task(_tunnel_ws_worker(i)) for i in range(num_tunnel_ws))
    await asyncio.sleep(4.5)
    Path(ready_file).write_text("ready", encoding="utf-8")
    await stop_event.wait()
    await asyncio.gather(*tasks, return_exceptions=True)
    Path(stats_file).write_text(json.dumps(dict(ws_frames_rx)), encoding="utf-8")


async def _drive_load(
    *,
    port: int,
    meta: dict[str, Any],
    rps_scale: float,
    num_update_ws: int,
    num_tunnel_ws: int,
    duration_s: float,
    do_stack_sample: bool,
    ws_stats_file: str | None = None,
) -> dict[str, Any]:
    base_url = f"http://127.0.0.1:{port}"
    headers = {"X-Forwarded-Email": OWNER}
    coord_id = meta["coord_id"]
    child_id = meta["child_id"]
    watch_ids = meta["watch_ids"]

    latencies: dict[str, list[float]] = defaultdict(list)
    errors: Counter[str] = Counter()
    all_latencies: list[float] = []

    limits = httpx.Limits(max_connections=256, max_keepalive_connections=128)
    async with httpx.AsyncClient(
        base_url=base_url, headers=headers, limits=limits, timeout=15.0
    ) as client:
        await client.get("/health")
        await client.get("/health", params={"session_ids": ",".join(watch_ids[:20])})
        await client.get(f"/v1/sessions/{coord_id}", params={"include_items": "false"})
        await client.post(
            f"/v1/sessions/{coord_id}/events",
            json={"type": "external_session_status", "data": {"status": "running"}},
        )
        await client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "external_session_usage",
                "data": {
                    "context_tokens": 55000,
                    "context_window": 200000,
                    "cumulative_input_tokens": 110000,
                    "cumulative_output_tokens": 22000,
                    "cumulative_cost_usd": 1.65,
                    "model": "model-medium",
                },
            },
        )
        await client.get(
            "/v1/sessions",
            params={
                "limit": 50,
                "visibility": "all",
                "sort_by": "updated_at",
                "order": "desc",
                "expand_families": "true",
            },
        )

        r = await client.post("/_bench/start")
        r.raise_for_status()

        sample_task: asyncio.Task[Any] | None = None
        if do_stack_sample:

            async def _trigger_sample() -> dict[str, Any]:
                await asyncio.sleep(1.5)
                resp = await client.post(
                    "/_bench/sample",
                    params={"duration_s": max(2.0, duration_s - 3.0), "interval_ms": 5.0},
                    timeout=duration_s + 15.0,
                )
                return resp.json()

            sample_task = asyncio.create_task(_trigger_sample())

        workloads: list[tuple[str, float, Any]] = [
            (
                "GET /health",
                1.0 * rps_scale,
                lambda: client.get("/health", headers={"X-Bench-Route": "GET /health"}),
            ),
            (
                "GET /health?session_ids=20",
                1.0 * rps_scale,
                lambda: client.get(
                    "/health",
                    params={"session_ids": ",".join(watch_ids[:20])},
                    headers={"X-Bench-Route": "GET /health?session_ids=20"},
                ),
            ),
            (
                "GET /v1/sessions",
                0.6 * rps_scale,
                lambda: client.get(
                    "/v1/sessions",
                    params={
                        "limit": 50,
                        "visibility": "all",
                        "sort_by": "updated_at",
                        "order": "desc",
                        "expand_families": "true",
                    },
                    headers={"X-Bench-Route": "GET /v1/sessions"},
                ),
            ),
            (
                "GET /v1/sessions/{id}",
                4.0 * rps_scale,
                lambda: client.get(
                    f"/v1/sessions/{coord_id}",
                    params={"include_items": "false"},
                    headers={"X-Bench-Route": "GET /v1/sessions/{id}"},
                ),
            ),
            (
                "POST /events (text_delta)",
                2.5 * rps_scale,
                lambda: client.post(
                    f"/v1/sessions/{coord_id}/events",
                    json={"type": "external_output_text_delta", "data": {"delta": "chunk"}},
                    headers={"X-Bench-Route": "POST /events (text_delta)"},
                ),
            ),
            (
                "POST /events (status)",
                1.0 * rps_scale,
                lambda: client.post(
                    f"/v1/sessions/{coord_id}/events",
                    json={"type": "external_session_status", "data": {"status": "running"}},
                    headers={"X-Bench-Route": "POST /events (status)"},
                ),
            ),
            (
                "POST /events (usage)",
                0.5 * rps_scale,
                lambda: client.post(
                    f"/v1/sessions/{child_id}/events",
                    json={
                        "type": "external_session_usage",
                        "data": {
                            "context_tokens": 55000,
                            "context_window": 200000,
                            "cumulative_input_tokens": 110000,
                            "cumulative_output_tokens": 22000,
                            "cumulative_cost_usd": 1.65,
                            "model": "model-medium",
                        },
                    },
                    headers={"X-Bench-Route": "POST /events (usage)"},
                ),
            ),
            (
                "PATCH /v1/sessions/{id}",
                1.4 * rps_scale,
                lambda: client.patch(
                    f"/v1/sessions/{coord_id}",
                    json={"labels": {"status.line": f"tick-{time.monotonic_ns()}"}},
                    headers={"X-Bench-Route": "PATCH /v1/sessions/{id}"},
                ),
            ),
        ]

        sem = asyncio.Semaphore(128)

        async def _fire_one(name: str, fn: Any) -> None:
            async with sem:
                t0 = time.perf_counter()
                try:
                    resp = await fn()
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    if resp.status_code not in (200, 202):
                        errors[f"{name}:{resp.status_code}"] += 1
                    else:
                        latencies[name].append(dt_ms)
                        all_latencies.append(dt_ms)
                except Exception as exc:  # noqa: BLE001 — tally all client errors
                    errors[f"{name}:{type(exc).__name__}"] += 1

        async def _pace_route(idx: int, name: str, rps: float, fn: Any) -> None:
            if rps <= 0:
                return
            interval = 1.0 / rps
            # Stagger route start phases to model independent client traffic rather
            # than artificial lockstep bursts on exact integer seconds.
            phase_offset = (idx / max(1, len(workloads))) * min(0.25, interval)
            end_time = time.perf_counter() + duration_s
            next_t = time.perf_counter() + phase_offset
            inflight: list[asyncio.Task[Any]] = []
            while True:
                now = time.perf_counter()
                if now >= end_time:
                    break
                if now < next_t:
                    await asyncio.sleep(next_t - now)
                inflight.append(asyncio.create_task(_fire_one(name, fn)))
                next_t += interval
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)

        await asyncio.gather(
            *[_pace_route(i, n, rps, fn) for i, (n, rps, fn) in enumerate(workloads)]
        )

        stop_stats = (await client.post("/_bench/stop")).json()
        sample_result = await sample_task if sample_task is not None else None

    ws_frames_rx: dict[str, int] = {}
    if ws_stats_file and Path(ws_stats_file).exists():
        ws_frames_rx = json.loads(Path(ws_stats_file).read_text(encoding="utf-8"))

    route_stats = {
        name: {
            "count": len(vals),
            "p50_ms": round(_percentile(vals, 50), 1),
            "p90_ms": round(_percentile(vals, 90), 1),
            "p95_ms": round(_percentile(vals, 95), 1),
            "p99_ms": round(_percentile(vals, 99), 1),
            "max_ms": round(max(vals), 1),
        }
        for name, _, _ in workloads
        if (vals := latencies.get(name, []))
    }
    total_reqs = len(all_latencies)
    achieved_rps = round(total_reqs / max(0.1, stop_stats["wall_s"]), 1)
    return {
        "scale": rps_scale,
        "update_ws": num_update_ws,
        "tunnel_ws": num_tunnel_ws,
        "completed": total_reqs,
        "achieved_rps": achieved_rps,
        "errors": dict(errors),
        "server": stop_stats,
        "overall_latency_ms": {
            "p50": round(_percentile(all_latencies, 50), 1),
            "p90": round(_percentile(all_latencies, 90), 1),
            "p95": round(_percentile(all_latencies, 95), 1),
            "p99": round(_percentile(all_latencies, 99), 1),
        },
        "routes": route_stats,
        "ws_frames_rx": dict(ws_frames_rx),
        "stack_report": sample_result.get("report") if isinstance(sample_result, dict) else None,
    }


def _print_summary(summary: dict[str, Any]) -> None:
    srv = summary["server"]
    ov = summary["overall_latency_ms"]
    print(f"\n{'=' * 100}")
    print(
        f"CONCURRENT LOAD SUMMARY | scale={summary['scale']}x | "
        f"WS={summary['update_ws']} updates + {summary['tunnel_ws']} tunnels | "
        f"duration={srv['wall_s']}s | "
        f"completed={summary['completed']} ({summary['achieved_rps']:.1f} req/s) | "
        f"errors={summary['errors']}"
    )
    print(
        f"SERVER CPU: total={srv['total_cpu_pct']}% "
        f"(event_loop_thread={srv['main_thread_cpu_pct']}%, "
        f"worker_threads={srv['worker_threads_cpu_pct']}%)"
    )
    print(
        f"EVENT-LOOP LAG ({srv['lag_count']} samples): "
        f"p50={srv['lag_p50_ms']}ms | p95={srv['lag_p95_ms']}ms | "
        f"p99={srv['lag_p99_ms']}ms | max={srv['lag_max_ms']}ms"
    )
    print(
        f"OVERALL HTTP LATENCY (client RTT): p50={ov['p50']:.1f}ms | "
        f"p90={ov['p90']:.1f}ms | p95={ov['p95']:.1f}ms | p99={ov['p99']:.1f}ms"
    )
    srv_ov = srv.get("server_overall_latency_ms")
    if isinstance(srv_ov, dict):
        print(
            f"OVERALL HTTP LATENCY (server ASGI): p50={srv_ov['p50']:.2f}ms | "
            f"p90={srv_ov['p90']:.2f}ms | p95={srv_ov['p95']:.2f}ms | p99={srv_ov['p99']:.2f}ms"
        )
    print(f"WS FRAMES RX: {summary['ws_frames_rx']}")
    print(f"{'-' * 108}")
    print(
        f"{'Route':<30} {'N':>5} {'srv_p50':>8} {'srv_p95':>8} "
        f"{'cli_p50':>8} {'cli_p95':>8} {'cli_max':>8}"
    )
    srv_routes = srv.get("server_routes", {})
    for name, stats in summary["routes"].items():
        sr = srv_routes.get(name, {})
        print(
            f"{name:<30} {stats['count']:>5} {sr.get('p50_ms', 0.0):>8.2f} "
            f"{sr.get('p95_ms', 0.0):>8.2f} {stats['p50_ms']:>8.1f} "
            f"{stats['p95_ms']:>8.1f} {stats['max_ms']:>8.1f}"
        )
    stack_report = summary.get("stack_report")
    if isinstance(stack_report, str):
        print(f"{'-' * 100}")
        report_lines = stack_report.splitlines()
        stack_lines = [line for line in report_lines if line and not line.startswith("#")]
        meta_lines = [line for line in report_lines if line.startswith("#")]
        print("STACK SAMPLER (top 30 active non-idle frames):")
        shown = 0
        for line in stack_lines:
            if (
                any(
                    idle in line
                    for idle in (
                        "selectors.py:select",
                        "threading.py:wait",
                        "queue.py:get",
                        "concurrent/futures/thread.py:_worker",
                    )
                )
                and "sqlalchemy" not in line
                and "omnigent" not in line
            ):
                continue
            parts = line.rsplit(" ", 1)
            if len(parts) == 2:
                stack, cnt = parts
                segs = stack.split(";")
                short = ";".join([segs[0], *segs[-4:]]) if len(segs) > 5 else stack
                print(f"  {cnt:>5}x  {short}")
                shown += 1
                if shown >= 30:
                    break
        for meta_line in meta_lines:
            print(f"  {meta_line}")


def _check_thresholds(summary: dict[str, Any]) -> list[str]:
    failures: list[str] = []
    if summary["errors"]:
        failures.append(f"HTTP errors observed: {summary['errors']}")
    scale = float(summary.get("scale", 1.0))
    if scale > 5.0:
        return failures
    route_bar_ms = 25.0 if scale <= 1.0 else 50.0
    srv = summary["server"]
    overall_ms = srv.get("server_overall_latency_ms") or summary["overall_latency_ms"]
    routes = srv.get("server_routes") or summary["routes"]
    if overall_ms["p95"] > route_bar_ms:
        failures.append(f"Overall p95 {overall_ms['p95']}ms > {route_bar_ms:.0f}ms")
    for route_name in ("GET /health", "GET /health?session_ids=20"):
        route_p95 = routes.get(route_name, {}).get("p95_ms", 0.0)
        if route_p95 > 5.0:
            failures.append(f"{route_name} p95 {route_p95}ms > 5ms")
    for route_name in ("GET /v1/sessions", "GET /v1/sessions/{id}"):
        route_p95 = routes.get(route_name, {}).get("p95_ms", 0.0)
        if route_p95 > route_bar_ms:
            failures.append(f"{route_name} p95 {route_p95}ms > {route_bar_ms:.0f}ms")
    if summary["server"]["lag_p95_ms"] > 5.0:
        failures.append(f"Event-loop lag p95 {summary['server']['lag_p95_ms']}ms > 5ms")
    if scale >= 5.0 and summary["achieved_rps"] < 50.0:
        failures.append(f"Achieved RPS {summary['achieved_rps']} < 50.0 at {scale}x")
    return failures


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--ws-client", action="store_true")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--meta-file", type=str, default="")
    parser.add_argument("--ready-file", type=str, default="")
    parser.add_argument("--stats-file", type=str, default="")
    parser.add_argument("--valid-bundle", action="store_true", default=False)
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--update-ws", type=int, default=20)
    parser.add_argument("--tunnel-ws", type=int, default=35)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--no-sample", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    if args.server:
        _run_server(port=args.port, meta_file=args.meta_file, use_valid_bundle=args.valid_bundle)
        return

    if args.ws_client:
        meta = json.loads(Path(args.meta_file).read_text(encoding="utf-8"))
        _run_async(
            _run_ws_swarm(
                port=args.port,
                watch_ids=meta["watch_ids"],
                num_update_ws=args.update_ws,
                num_tunnel_ws=args.tunnel_ws,
                ready_file=args.ready_file,
                stats_file=args.stats_file,
            )
        )
        return

    port = _free_port()
    with tempfile.TemporaryDirectory() as tmpdir:
        meta_file = str(Path(tmpdir) / "meta.json")
        ws_ready_file = str(Path(tmpdir) / "ws_ready")
        ws_stats_file = str(Path(tmpdir) / "ws_stats.json")
        cmd = [
            sys.executable,
            __file__,
            "--server",
            "--port",
            str(port),
            "--meta-file",
            meta_file,
        ]
        if args.valid_bundle:
            cmd.append("--valid-bundle")
        empty_cfg = Path(tmpdir) / "empty-config.yaml"
        empty_cfg.write_text("{}\n", encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{_REPO_ROOT}:{env.get('PYTHONPATH', '')}"
        env["OMNIGENT_CONFIG"] = str(empty_cfg)
        proc = subprocess.Popen(cmd, env=env)
        ws_proc: subprocess.Popen[bytes] | None = None
        try:
            deadline = time.perf_counter() + 20.0
            while time.perf_counter() < deadline:
                if Path(meta_file).exists():
                    try:
                        r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0)
                        if r.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                time.sleep(0.2)
            else:
                raise RuntimeError("Server failed to start within 20s")
            meta = json.loads(Path(meta_file).read_text(encoding="utf-8"))
            if args.update_ws > 0 or args.tunnel_ws > 0:
                ws_cmd = [
                    sys.executable,
                    __file__,
                    "--ws-client",
                    "--port",
                    str(port),
                    "--meta-file",
                    meta_file,
                    "--ready-file",
                    ws_ready_file,
                    "--stats-file",
                    ws_stats_file,
                    "--update-ws",
                    str(args.update_ws),
                    "--tunnel-ws",
                    str(args.tunnel_ws),
                ]
                ws_proc = subprocess.Popen(ws_cmd, env=env)
                ws_deadline = time.perf_counter() + 25.0
                while time.perf_counter() < ws_deadline:
                    if Path(ws_ready_file).exists():
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError("WS swarm failed to connect within 25s")
            summary = _run_async(
                _drive_load(
                    port=port,
                    meta=meta,
                    rps_scale=args.scale,
                    num_update_ws=args.update_ws,
                    num_tunnel_ws=args.tunnel_ws,
                    duration_s=args.duration,
                    do_stack_sample=not args.no_sample,
                    ws_stats_file=ws_stats_file,
                )
            )
            if ws_proc is not None:
                ws_proc.terminate()
                try:
                    ws_proc.wait(timeout=8.0)
                except subprocess.TimeoutExpired:
                    ws_proc.kill()
                if Path(ws_stats_file).exists():
                    summary["ws_frames_rx"] = json.loads(
                        Path(ws_stats_file).read_text(encoding="utf-8")
                    )
        finally:
            if ws_proc is not None and ws_proc.poll() is None:
                ws_proc.kill()
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()

    if args.json:
        printable = {k: v for k, v in summary.items() if k != "stack_report"}
        print(json.dumps(printable, indent=2))
    else:
        _print_summary(summary)

    if args.check:
        failures = _check_thresholds(summary)
        if failures:
            for item in failures:
                print(f"CHECK FAILED: {item}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
