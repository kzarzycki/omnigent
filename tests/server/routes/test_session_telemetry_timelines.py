"""Unit and route integration tests for usage timeline and wait-transition telemetry."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection

from omnigent.errors import OmnigentError
from omnigent.server import session_live_state, session_wait_telemetry
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, AuthProvider
from omnigent.server.routes._sessions.orchestration import (
    _accumulate_session_usage,
    _persist_native_cumulative_usage,
    _relay_turn_usage_accumulator,
)
from omnigent.server.routes.sessions.routes_subscriptions import register_subscriptions_routes
from omnigent.server.routes.sessions.routes_telemetry import register_telemetry_routes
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
