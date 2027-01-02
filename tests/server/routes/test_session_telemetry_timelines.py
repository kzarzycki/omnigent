"""Unit and route integration tests for usage timeline and wait-transition telemetry."""

from __future__ import annotations

import json
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.server import session_live_state, session_subscriptions, session_wait_telemetry
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.routes._sessions.orchestration import (
    _accumulate_session_usage,
    _persist_native_cumulative_usage,
    _relay_runner_stream_once,
    _relay_turn_usage_accumulator,
)
from omnigent.server.routes.sessions.routes_events import register_events_routes
from omnigent.server.routes.sessions.routes_subscriptions import register_subscriptions_routes
from omnigent.server.routes.sessions.routes_telemetry import register_telemetry_routes
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


class _HeaderAuthProvider(AuthProvider):
    """Simple test auth provider reading ``X-Test-User``."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return request.headers.get("X-Test-User")


def _drain_live_state() -> None:
    session_live_state.submit("test_barrier", lambda: None).result(timeout=5)


def _build_telemetry_app(
    store: SqlAlchemyConversationStore,
    *,
    permission_store: SqlAlchemyPermissionStore | None = None,
    auth_provider: AuthProvider | None = None,
) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    router = APIRouter(prefix="/v1")
    register_telemetry_routes(
        router,
        conversation_store=store,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )
    register_subscriptions_routes(
        router,
        conversation_store=store,
        auth_provider=auth_provider,
        permission_store=permission_store,
    )
    app.include_router(router)
    return app


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SqlAlchemyConversationStore]:
    uri = f"sqlite:///{tmp_path / 'telemetry_routes.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    session_live_state.configure(conv_store)
    _relay_turn_usage_accumulator.clear()
    try:
        yield conv_store
    finally:
        _drain_live_state()
        session_live_state.configure(None)
        _relay_turn_usage_accumulator.clear()


def test_relay_usage_timeline_combines_mid_turn_deltas_without_double_counting(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = store.create_conversation(title="relay-usage")

    # Turn 1: two mid-turn deltas + terminal remainder -> ONE combined snapshot.
    _accumulate_session_usage(
        {
            "usage": {
                "input_tokens": 100,
                "output_tokens": 25,
                "cache_read_input_tokens": 40,
                "cost_usd": 0.01,
                "model": "test-model-a",
                "context_tokens": 1500,
                "context_window": 200000,
            }
        },
        conv.id,
        store,
        response_id="resp_turn_1",
        is_delta=True,
    )
    _accumulate_session_usage(
        {
            "usage": {
                "input_tokens": 200,
                "output_tokens": 50,
                "cache_creation_input_tokens": 30,
                "cost_usd": 0.02,
                "model": "test-model-a",
                "context_tokens": 2500,
            }
        },
        conv.id,
        store,
        response_id="resp_turn_1",
        is_delta=True,
    )
    assert store.list_usage_snapshots(conv.id)[0] == []

    _accumulate_session_usage(
        {
            "id": "resp_turn_1",
            "usage": {
                "input_tokens": 50,
                "output_tokens": 15,
                "reasoning_output_tokens": 10,
                "cost_usd": 0.005,
                "model": "test-model-a",
                "context_tokens": 3000,
                "context_window": 200000,
            },
        },
        conv.id,
        store,
        response_id="resp_turn_1",
        record_snapshot=True,
    )
    assert (conv.id, "resp_turn_1") not in _relay_turn_usage_accumulator

    # Turn 2: all usage arrived mid-turn; terminal event carries empty usage -> still 1 snapshot.
    _accumulate_session_usage(
        {
            "usage": {
                "input_tokens": 300,
                "output_tokens": 60,
                "cost_usd": 0.03,
                "model": "test-model-b",
                "context_tokens": 5000,
                "context_window": 200000,
            }
        },
        conv.id,
        store,
        response_id="resp_turn_2",
        is_delta=True,
    )
    _accumulate_session_usage(
        {"id": "resp_turn_2", "usage": {}},
        conv.id,
        store,
        response_id="resp_turn_2",
        record_snapshot=True,
    )
    assert (conv.id, "resp_turn_2") not in _relay_turn_usage_accumulator

    client = TestClient(_build_telemetry_app(store))
    resp = client.get(f"/v1/sessions/{conv.id}/usage-timeline")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["object"] == "session_usage_timeline"
    assert body["session_id"] == conv.id
    assert body["total_snapshots"] == 2
    assert body["has_more"] is False

    snap1, snap2 = body["data"]
    assert snap1["turn_index"] == 1
    assert snap1["response_id"] == "resp_turn_1"
    assert snap1["model"] == "test-model-a"
    assert snap1["input_tokens"] == 350
    assert snap1["output_tokens"] == 90
    assert snap1["cache_read_input_tokens"] == 40
    assert snap1["cache_creation_input_tokens"] == 30
    assert snap1["reasoning_output_tokens"] == 10
    assert snap1["cost_usd"] == pytest.approx(0.035)
    assert snap1["cumulative_cost_usd"] == pytest.approx(0.035)
    assert snap1["context_tokens"] == 3000
    assert snap1["context_window"] == 200000
    assert snap1["source"] == "relay_turn"

    assert snap2["turn_index"] == 2
    assert snap2["response_id"] == "resp_turn_2"
    assert snap2["model"] == "test-model-b"
    assert snap2["input_tokens"] == 300
    assert snap2["output_tokens"] == 60
    assert snap2["cost_usd"] == pytest.approx(0.03)
    assert snap2["cumulative_cost_usd"] == pytest.approx(0.065)
    assert snap2["context_tokens"] == 5000

    # Pagination & ordering
    desc_resp = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline", params={"order": "desc", "limit": 1}
    )
    assert desc_resp.status_code == 200
    desc_body = desc_resp.json()
    assert desc_body["has_more"] is True
    assert desc_body["total_snapshots"] == 2
    assert desc_body["data"][0]["turn_index"] == 2


def test_native_usage_snapshots_and_split_context_backfill(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = store.create_conversation(title="native-usage")

    # 1) Cost-only flush (as claude-native statusLine sends separately from context)
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_cost_usd": 0.12,
            "model": "test-native-model",
        },
        store,
    )
    # 2) Separate context-only flush -> backfills snapshot #1 instead of adding a duplicate row
    _persist_native_cumulative_usage(
        conv.id,
        {
            "context_tokens": 42000,
            "context_window": 200000,
        },
        store,
    )
    # 3) Repeated context-only flush with no growth -> leaves snapshot #1 context intact
    _persist_native_cumulative_usage(
        conv.id,
        {
            "context_tokens": 99999,
            "context_window": 200000,
        },
        store,
    )
    # 4) Token + cost flush (codex-native / next turn)
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 1000,
            "cumulative_cache_read_input_tokens": 400,
            "cumulative_cache_creation_input_tokens": 100,
            "cumulative_output_tokens": 250,
            "cumulative_reasoning_output_tokens": 80,
            "cumulative_cost_usd": 0.25,
            "context_tokens": 55000,
            "context_window": 200000,
            "model": "test-native-model",
        },
        store,
    )

    snapshots, has_more, total = store.list_usage_snapshots(conv.id)
    assert has_more is False
    assert total == 2

    assert snapshots[0].turn_index == 1
    assert snapshots[0].source == "native_usage"
    assert snapshots[0].cost_usd == pytest.approx(0.12)
    assert snapshots[0].cumulative_cost_usd == pytest.approx(0.12)
    assert snapshots[0].context_tokens == 42000
    assert snapshots[0].context_window == 200000

    assert snapshots[1].turn_index == 2
    assert snapshots[1].input_tokens == 500  # 1000 total - 400 cache_read - 100 cache_create
    assert snapshots[1].cache_read_input_tokens == 400
    assert snapshots[1].cache_creation_input_tokens == 100
    assert snapshots[1].output_tokens == 250
    assert snapshots[1].reasoning_output_tokens == 80
    assert snapshots[1].cost_usd == pytest.approx(0.13)
    assert snapshots[1].cumulative_cost_usd == pytest.approx(0.25)
    assert snapshots[1].context_tokens == 55000


def test_wait_transitions_automatic_explicit_subscriptions_and_runner_lifecycle(
    store: SqlAlchemyConversationStore,
) -> None:
    parent = store.create_conversation(title="coordinator", runner_id="runner-1")
    child = store.create_conversation(
        kind="sub_agent",
        title="worker:1",
        parent_conversation_id=parent.id,
        runner_id="runner-1",
    )
    archived = store.create_conversation(title="archived-session", runner_id="runner-1")
    store.update_conversation(archived.id, archived=True)

    client = TestClient(_build_telemetry_app(store))

    # 1) Automatic idle -> user_or_pm, running -> closes with turn_started
    session_live_state.persist_live_status(parent.id, "idle")
    _drain_live_state()
    session_live_state.persist_live_status(parent.id, "running")
    _drain_live_state()

    # 2) Active child -> waiting records child_session with target_id=child.id
    session_live_state.record_child_status(
        child.id, parent.id, "running", handoffs=session_live_state.handoff_count(child.id)
    )
    session_live_state.persist_live_status(parent.id, "waiting")
    _drain_live_state()
    session_live_state.record_child_status(
        child.id, parent.id, "idle", handoffs=session_live_state.handoff_count(child.id)
    )

    # 3) Explicit host_lock supersedes open transition, dedupes identical POST, closes on resumed
    lock_resp = client.post(
        f"/v1/sessions/{parent.id}/wait-state",
        json={
            "state": "waiting",
            "wait_kind": "host_lock",
            "target_id": "example-host-01",
            "detail": "waiting for build slot",
        },
    )
    assert lock_resp.status_code == 200, lock_resp.text
    first_lock_id = lock_resp.json()["transition"]["id"]

    dedupe_resp = client.post(
        f"/v1/sessions/{parent.id}/wait-state",
        json={
            "state": "waiting",
            "wait_kind": "host_lock",
            "target_id": "example-host-01",
            "detail": "waiting for build slot",
        },
    )
    assert dedupe_resp.status_code == 200
    assert dedupe_resp.json()["transition"]["id"] == first_lock_id

    ci_resp = client.post(
        f"/v1/sessions/{parent.id}/wait-state",
        json={
            "state": "waiting",
            "wait_kind": "ci_queue",
            "target_id": "pr-42",
        },
    )
    assert ci_resp.status_code == 200

    resume_resp = client.post(
        f"/v1/sessions/{parent.id}/wait-state",
        json={"state": "resumed", "wake_trigger": "ci_green"},
    )
    assert resume_resp.status_code == 200
    assert resume_resp.json()["closed"] is True
    assert resume_resp.json()["transition"]["wake_trigger"] == "ci_green"
    assert resume_resp.json()["transition"]["duration_seconds"] is not None

    # Invalid waiting request without wait_kind
    bad_resp = client.post(f"/v1/sessions/{parent.id}/wait-state", json={"state": "waiting"})
    assert bad_resp.status_code == 400

    # 4) Subscription while idle updates wait_kind=child_session; delivery wake trigger
    session_live_state.persist_live_status(parent.id, "idle")
    _drain_live_state()
    sub_resp = client.post(
        f"/v1/sessions/{parent.id}/subscriptions", json={"session_id": child.id}
    )
    assert sub_resp.status_code == 200, sub_resp.text
    _drain_live_state()
    session_wait_telemetry.note_wake_trigger(parent.id, "subscription_delivery")
    session_live_state.persist_live_status(parent.id, "running")
    _drain_live_state()

    # 5) Runner offline + reconnect skips archived sessions
    session_live_state.clear_runner_liveness("runner-1")
    _drain_live_state()
    session_wait_telemetry.submit_runner_reconnected_for_sessions(store, "runner-1", [parent.id])
    _drain_live_state()

    timeline_resp = client.get(f"/v1/sessions/{parent.id}/wait-transitions")
    assert timeline_resp.status_code == 200, timeline_resp.text
    timeline = timeline_resp.json()
    assert timeline["object"] == "session_wait_timeline"
    assert timeline["session_id"] == parent.id
    kinds = [(row["wait_kind"], row["target_id"], row["wake_trigger"]) for row in timeline["data"]]

    assert ("user_or_pm", None, "turn_started") in kinds
    assert ("child_session", child.id, "transition:host_lock") in kinds
    assert ("host_lock", "example-host-01", "transition:ci_queue") in kinds
    assert ("ci_queue", "pr-42", "ci_green") in kinds
    assert ("child_session", child.id, "subscription_delivery") in kinds
    assert ("runner_offline", "runner-1", "runner_reconnected") in kinds

    # Archived session was never given a runner_offline transition
    assert store.list_wait_transitions(archived.id)[0] == []


def test_telemetry_routes_enforce_read_and_edit_permissions(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'auth.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    perm_store = SqlAlchemyPermissionStore(uri)
    conv = conv_store.create_conversation(title="private-session")
    perm_store.grant("alice", conv.id, LEVEL_OWNER)
    perm_store.grant("bob", conv.id, LEVEL_READ)
    perm_store.grant("carol", conv.id, LEVEL_EDIT)

    client = TestClient(
        _build_telemetry_app(
            conv_store,
            permission_store=perm_store,
            auth_provider=_HeaderAuthProvider(),
        )
    )

    # Stranger gets 403/404 (denied) on all endpoints
    assert client.get(
        f"/v1/sessions/{conv.id}/usage-timeline", headers={"X-Test-User": "mallory"}
    ).status_code in (403, 404)
    assert client.get(
        f"/v1/sessions/{conv.id}/wait-transitions", headers={"X-Test-User": "mallory"}
    ).status_code in (403, 404)
    assert client.post(
        f"/v1/sessions/{conv.id}/wait-state",
        headers={"X-Test-User": "mallory"},
        json={"state": "waiting", "wait_kind": "host_lock"},
    ).status_code in (403, 404)

    # Read-only user (bob) can read both timelines, but cannot POST wait-state
    assert (
        client.get(
            f"/v1/sessions/{conv.id}/usage-timeline", headers={"X-Test-User": "bob"}
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/v1/sessions/{conv.id}/wait-transitions", headers={"X-Test-User": "bob"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/v1/sessions/{conv.id}/wait-state",
            headers={"X-Test-User": "bob"},
            json={"state": "waiting", "wait_kind": "host_lock"},
        ).status_code
        == 403
    )

    # Editor (carol) can POST wait-state
    assert (
        client.post(
            f"/v1/sessions/{conv.id}/wait-state",
            headers={"X-Test-User": "carol"},
            json={"state": "waiting", "wait_kind": "host_lock", "target_id": "example-host-02"},
        ).status_code
        == 200
    )


def test_timeline_keyset_pagination_asc_desc_and_same_ms_tiebreaker(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = store.create_conversation(title="keyset-paging")
    s1 = store.record_usage_snapshot(
        conv.id, recorded_at_ms=5000, input_tokens=10, output_tokens=1, source="relay_turn"
    )
    s2 = store.record_usage_snapshot(
        conv.id, recorded_at_ms=5000, input_tokens=20, output_tokens=2, source="relay_turn"
    )
    s3 = store.record_usage_snapshot(
        conv.id, recorded_at_ms=5000, input_tokens=30, output_tokens=3, source="relay_turn"
    )
    s4 = store.record_usage_snapshot(
        conv.id, recorded_at_ms=6000, input_tokens=40, output_tokens=4, source="relay_turn"
    )
    expected_usage_asc = [row.id for row in sorted([s1, s2, s3], key=lambda r: r.id)] + [s4.id]

    client = TestClient(_build_telemetry_app(store))

    # Asc keyset pagination across same-millisecond usage rows
    p1 = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline", params={"order": "asc", "limit": 2}
    ).json()
    assert p1["has_more"] is True
    last_p1 = p1["data"][-1]
    p2 = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline",
        params={
            "order": "asc",
            "limit": 2,
            "after_ms": last_p1["recorded_at_ms"],
            "after_id": last_p1["id"],
        },
    ).json()
    assert p2["has_more"] is False
    assert [row["id"] for row in p1["data"] + p2["data"]] == expected_usage_asc

    # Desc keyset pagination across same-millisecond usage rows
    d1 = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline", params={"order": "desc", "limit": 2}
    ).json()
    assert d1["has_more"] is True
    last_d1 = d1["data"][-1]
    d2 = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline",
        params={
            "order": "desc",
            "limit": 2,
            "after_ms": last_d1["recorded_at_ms"],
            "after_id": last_d1["id"],
        },
    ).json()
    assert d2["has_more"] is False
    assert [row["id"] for row in d1["data"] + d2["data"]] == list(reversed(expected_usage_asc))

    # Desc with after_ms only filters strictly earlier rows (< after_ms)
    earlier = client.get(
        f"/v1/sessions/{conv.id}/usage-timeline",
        params={"order": "desc", "after_ms": 6000},
    ).json()
    assert len(earlier["data"]) == 3
    assert all(row["recorded_at_ms"] < 6000 for row in earlier["data"])

    # Wait-transition keyset pagination across same-millisecond rows
    w1 = store.record_wait_transition(conv.id, wait_kind="user_or_pm", started_at_ms=7000)
    w2 = store.record_wait_transition(
        conv.id, wait_kind="host_lock", target_id="host-a", started_at_ms=7000
    )
    w3 = store.record_wait_transition(
        conv.id, wait_kind="ci_queue", target_id="pr-1", started_at_ms=7000
    )
    w4 = store.record_wait_transition(
        conv.id, wait_kind="runner_offline", target_id="runner-1", started_at_ms=8000
    )
    expected_wait_asc = [row.id for row in sorted([w1, w2, w3], key=lambda r: r.id)] + [w4.id]

    wa1 = client.get(
        f"/v1/sessions/{conv.id}/wait-transitions", params={"order": "asc", "limit": 2}
    ).json()
    assert wa1["has_more"] is True
    last_wa1 = wa1["data"][-1]
    wa2 = client.get(
        f"/v1/sessions/{conv.id}/wait-transitions",
        params={
            "order": "asc",
            "limit": 2,
            "after_ms": last_wa1["started_at_ms"],
            "after_id": last_wa1["id"],
        },
    ).json()
    assert wa2["has_more"] is False
    assert [row["id"] for row in wa1["data"] + wa2["data"]] == expected_wait_asc

    wp1 = client.get(
        f"/v1/sessions/{conv.id}/wait-transitions", params={"order": "desc", "limit": 2}
    ).json()
    assert wp1["has_more"] is True
    last_wp1 = wp1["data"][-1]
    wp2 = client.get(
        f"/v1/sessions/{conv.id}/wait-transitions",
        params={
            "order": "desc",
            "limit": 2,
            "after_ms": last_wp1["started_at_ms"],
            "after_id": last_wp1["id"],
        },
    ).json()
    assert wp2["has_more"] is False
    assert [row["id"] for row in wp1["data"] + wp2["data"]] == list(reversed(expected_wait_asc))

    wait_earlier = client.get(
        f"/v1/sessions/{conv.id}/wait-transitions",
        params={"order": "desc", "after_ms": 8000},
    ).json()
    assert len(wait_earlier["data"]) == 3
    assert all(row["started_at_ms"] < 8000 for row in wait_earlier["data"])

    # Invalid cursor requests return 400
    assert (
        client.get(
            f"/v1/sessions/{conv.id}/usage-timeline", params={"after_id": s1.id}
        ).status_code
        == 400
    )
    assert (
        client.get(
            f"/v1/sessions/{conv.id}/wait-transitions",
            params={"after_ms": 7000, "after_id": "not-a-uuid"},
        ).status_code
        == 400
    )


@pytest.mark.asyncio
async def test_relay_runner_stream_once_persists_combined_turn_snapshot(
    store: SqlAlchemyConversationStore,
) -> None:
    conv = store.create_conversation(title="relay-stream-snapshot")
    events = [
        {"type": "response.in_progress", "response": {"id": "resp_stream_1", "model": "model-a"}},
        {
            "type": "response.usage.delta",
            "response_id": "resp_stream_1",
            "usage": {
                "input_tokens": 400,
                "output_tokens": 80,
                "cache_read_input_tokens": 120,
                "cost_usd": 0.004,
                "model": "model-a",
            },
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_stream_1",
                "model": "model-a",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 20,
                    "cost_usd": 0.001,
                    "context_tokens": 500,
                    "context_window": 200000,
                    "model": "model-a",
                },
            },
        },
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text=body))

    async with httpx.AsyncClient(
        base_url="http://runner.example", transport=transport
    ) as runner_client:
        await _relay_runner_stream_once(conv.id, runner_client, store)

    client = TestClient(_build_telemetry_app(store))
    resp = client.get(f"/v1/sessions/{conv.id}/usage-timeline")
    assert resp.status_code == 200, resp.text
    timeline = resp.json()
    assert timeline["total_snapshots"] == 1
    snap = timeline["data"][0]
    assert snap["response_id"] == "resp_stream_1"
    assert snap["input_tokens"] == 500
    assert snap["output_tokens"] == 100
    assert snap["cache_read_input_tokens"] == 120
    assert snap["cost_usd"] == pytest.approx(0.005)
    assert snap["context_tokens"] == 500
    assert snap["context_window"] == 200000
    assert snap["source"] == "relay_turn"
    assert (conv.id, "resp_stream_1") not in _relay_turn_usage_accumulator


@pytest.mark.asyncio
async def test_real_events_and_subscription_delivery_set_wake_triggers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uri = f"sqlite:///{tmp_path / 'wake_triggers.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    agent_store = SqlAlchemyAgentStore(uri)
    session_live_state.configure(conv_store)

    parent = conv_store.create_conversation(title="wake-parent", runner_id="runner-wake")
    peer = conv_store.create_conversation(title="wake-peer", runner_id="runner-wake")
    child = conv_store.create_conversation(
        kind="sub_agent",
        title="worker:wake",
        parent_conversation_id=parent.id,
        runner_id="runner-wake",
    )

    mock_runner_client = httpx.AsyncClient(
        base_url="http://runner.example",
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={"accepted": True})),
    )

    routed_runner = types.SimpleNamespace(client=mock_runner_client, runner_id="runner-wake")

    class _FakeRunnerRouter:
        def client_for_session_resources(self, _session_id: str, **_kwargs: object) -> Any:
            return routed_runner

        def client_for_session_control(self, _session_id: str, **_kwargs: object) -> Any:
            return routed_runner

        def require_runtime_support(self, _conversation: object) -> None:
            return None

    import omnigent.server.routes._sessions.orchestration as orchestration_mod
    import omnigent.server.routes.sessions.routes_events as routes_events_mod

    monkeypatch.setattr(orchestration_mod, "_ensure_runner_relay", lambda *_a, **_k: None)

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    router = APIRouter(prefix="/v1")
    register_events_routes(
        router,
        conversation_store=conv_store,
        agent_store=agent_store,
        runner_router=_FakeRunnerRouter(),  # type: ignore[arg-type]
    )
    register_telemetry_routes(router, conversation_store=conv_store)
    app.include_router(router)
    client = TestClient(app)

    # 1) Real user message through POST /v1/sessions/{id}/events -> wake_trigger="user_message"
    session_live_state.persist_live_status(parent.id, "idle")
    _drain_live_state()
    user_resp = client.post(
        f"/v1/sessions/{parent.id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        },
    )
    assert user_resp.status_code == 202, user_resp.text
    session_live_state.persist_live_status(parent.id, "running")
    _drain_live_state()

    # 2) Real peer session_message through POST /v1/sessions/{id}/events -> "session_message"
    monkeypatch.setattr(
        routes_events_mod, "require_orchestration_source", lambda *_args, **_kwargs: peer
    )
    session_live_state.persist_live_status(parent.id, "idle")
    _drain_live_state()
    peer_resp = client.post(
        f"/v1/sessions/{parent.id}/events",
        json={"type": "session_message", "data": {"message": "peer update"}},
    )
    assert peer_resp.status_code == 202, peer_resp.text
    session_live_state.persist_live_status(parent.id, "running")
    _drain_live_state()

    # 3) Real subscription delivery through session_subscriptions._attempt
    conv_store.add_session_subscription(parent.id, child.id)
    session_live_state.persist_live_status(parent.id, "idle")
    _drain_live_state()

    delivered: list[tuple[str, str]] = []

    async def _post_notice(
        target_session_id: str, _owner: str | None, text: str, **_kwargs: Any
    ) -> None:
        delivered.append((target_session_id, text))

    session_subscriptions.configure(conv_store, None, _post_notice)
    try:
        conv_store.enqueue_subscription_deliveries(
            [parent.id], child.id, "evt-wake-1", 1, due_at=0
        )
        await session_subscriptions._attempt(
            conv_store,
            parent.id,
            child.id,
            "evt-wake-1",
            1,
            1,
            None,
            None,
        )
    finally:
        session_subscriptions.configure(None, None, None)

    assert len(delivered) == 1
    session_live_state.persist_live_status(parent.id, "running")
    _drain_live_state()
    await mock_runner_client.aclose()

    rows, _ = conv_store.list_wait_transitions(parent.id)
    triggers = [row.wake_trigger for row in rows]
    assert triggers == ["user_message", "session_message", "subscription_delivery"]


@pytest.mark.asyncio
async def test_app_runner_disconnect_crash_and_reconnect_wait_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.server.app as app_module
    import omnigent.server.routes.host_tunnel as host_tunnel_module
    import omnigent.server.routes.sessions as sessions_routes
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.routes.host_tunnel import (
        create_host_tunnel_router as real_create_host_router,
    )
    from omnigent.server.routes.runner_tunnel import (
        create_runner_tunnel_router as real_create_runner_router,
    )
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.host_store import HostStore

    captured: dict[str, Any] = {}

    def _capture_runner_router(*args: Any, **kwargs: Any) -> Any:
        captured["on_runner_disconnect"] = kwargs.get("on_runner_disconnect")
        captured["on_runner_connect"] = kwargs.get("on_runner_connect")
        return real_create_runner_router(*args, **kwargs)

    def _capture_host_router(*args: Any, **kwargs: Any) -> Any:
        captured["on_runner_exited"] = kwargs.get("on_runner_exited")
        return real_create_host_router(*args, **kwargs)

    monkeypatch.setattr(app_module, "create_runner_tunnel_router", _capture_runner_router)
    monkeypatch.setattr(host_tunnel_module, "create_host_tunnel_router", _capture_host_router)

    uri = f"sqlite:///{tmp_path / 'app_runner_lifecycle.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    agent_store = SqlAlchemyAgentStore(uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=agent_store,
        file_store=SqlAlchemyFileStore(uri),
        conversation_store=conv_store,
        host_store=HostStore(uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
    )

    on_disconnect: Any = captured["on_runner_disconnect"]
    on_connect: Any = captured["on_runner_connect"]
    on_exited: Any = captured["on_runner_exited"]
    assert on_disconnect is not None and on_connect is not None and on_exited is not None

    # Scenario 1: Graceful disconnect -> grace failure -> reconnect -> user turn
    conv = conv_store.create_conversation(title="graceful-drop", runner_id="runner-live")
    session_live_state.persist_live_status(conv.id, "running")
    _drain_live_state()

    disconnected_conn = types.SimpleNamespace(
        generation=1,
        superseded=False,
        peer_close_reason=None,
        ended=None,
    )
    monkeypatch.setattr(app.state.tunnel_registry, "get", lambda _rid: None)
    await on_disconnect("runner-live", disconnected_conn)
    _drain_live_state()

    # Simulate disconnect grace timer publishing failed status; runner_offline must stay sticky
    session_live_state.persist_live_status(conv.id, "failed")
    _drain_live_state()
    open_after_fail = conv_store.get_open_wait_transition(conv.id)
    assert open_after_fail is not None
    assert open_after_fail.wait_kind == "runner_offline"
    assert open_after_fail.target_id == "runner-live"

    # Adding a subscription while runner_offline is open must also preserve runner_offline
    client = TestClient(app)
    sub_target = conv_store.create_conversation(title="sub-target-while-offline")
    session_live_state.persist_live_status(conv.id, "idle")
    _drain_live_state()
    sub_resp = client.post(
        f"/v1/sessions/{conv.id}/subscriptions",
        json={"session_id": sub_target.id},
    )
    assert sub_resp.status_code == 200, sub_resp.text
    _drain_live_state()
    open_after_sub = conv_store.get_open_wait_transition(conv.id)
    assert open_after_sub is not None
    assert open_after_sub.wait_kind == "runner_offline"
    assert open_after_sub.target_id == "runner-live"
    unsub_resp = client.delete(f"/v1/sessions/{conv.id}/subscriptions/{sub_target.id}")
    assert unsub_resp.status_code == 204

    # Reconnect must leave explicit host_lock waits on another session open
    locked = conv_store.create_conversation(title="host-locked-on-runner", runner_id="runner-live")
    lock_resp = client.post(
        f"/v1/sessions/{locked.id}/wait-state",
        json={"state": "waiting", "wait_kind": "host_lock", "target_id": "example-host-lock"},
    )
    assert lock_resp.status_code == 200, lock_resp.text
    _drain_live_state()

    # Reconnect closes runner_offline with runner_reconnected and immediately reopens user_or_pm
    async def _noop_async(*_a: object, **_k: object) -> None:
        return None

    live_conn = types.SimpleNamespace(
        generation=2,
        connected_at=0.0,
        hello=types.SimpleNamespace(capabilities=set()),
    )
    monkeypatch.setattr(app.state.tunnel_registry, "get", lambda _rid: live_conn)
    monkeypatch.setattr(
        app.state.runner_router,
        "client_for_session_resources",
        lambda *_a, **_k: types.SimpleNamespace(client=None, runner_id="runner-live"),
    )
    monkeypatch.setattr(sessions_routes, "_ensure_runner_relay", lambda *_a, **_k: None)
    monkeypatch.setattr(
        sessions_routes, "prefetch_session_routing_catalogs", lambda *_a, **_k: None
    )
    monkeypatch.setattr(sessions_routes, "_publish_runner_recovered_status", _noop_async)
    monkeypatch.setattr(
        app.state.runner_session_initializer, "require_generation", lambda *_a, **_k: None
    )
    await on_connect("runner-live", live_conn)
    _drain_live_state()

    rows_after_reconnect, _ = conv_store.list_wait_transitions(conv.id)
    closed_offline = [r for r in rows_after_reconnect if r.wait_kind == "runner_offline"]
    assert len(closed_offline) == 1
    assert closed_offline[0].wake_trigger == "runner_reconnected"
    assert closed_offline[0].ended_at_ms is not None

    reopened = conv_store.get_open_wait_transition(conv.id)
    assert reopened is not None
    assert reopened.wait_kind == "user_or_pm"

    # Reconnect must leave explicit non-runner_offline waits intact
    open_locked = conv_store.get_open_wait_transition(locked.id)
    assert open_locked is not None
    assert open_locked.wait_kind == "host_lock"
    assert open_locked.target_id == "example-host-lock"
    assert open_locked.ended_at_ms is None
    locked_rows, _ = conv_store.list_wait_transitions(locked.id)
    assert len(locked_rows) == 1
    assert locked_rows[0].wake_trigger is None

    # A subsequent user-started turn must NOT inherit wake_trigger="runner_reconnected"
    session_wait_telemetry.note_wake_trigger(conv.id, "user_message", overwrite=False)
    session_live_state.persist_live_status(conv.id, "running")
    _drain_live_state()
    final_rows, _ = conv_store.list_wait_transitions(conv.id)
    closed_reopened = next(r for r in final_rows if r.id == reopened.id)
    assert closed_reopened.wake_trigger == "user_message"

    # Scenario 2: Crash report (_on_runner_exited) records runner_offline
    crashed = conv_store.create_conversation(title="crashed-session", runner_id="runner-crash")
    await on_exited("host-example-1", "runner-crash", "runner exited with code 1")
    _drain_live_state()
    crash_open = conv_store.get_open_wait_transition(crashed.id)
    assert crash_open is not None
    assert crash_open.wait_kind == "runner_offline"
    assert crash_open.target_id == "runner-crash"
