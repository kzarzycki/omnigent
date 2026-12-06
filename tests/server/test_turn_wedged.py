"""Tests for deterministic ``session.turn_wedged`` detection and snapshot exposure."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest
from pydantic import TypeAdapter

from omnigent.entities import MessageData, NewConversationItem
from omnigent.runtime import pending_inputs, session_stream
from omnigent.server import turn_wedged
from omnigent.server.routes._sessions import common as _sessions_common
from omnigent.server.schemas import ServerStreamEvent
from omnigent.server.startup_inputs import PENDING_INPUT_RESPONSE_ID
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_session


@pytest.fixture(autouse=True)
def _reset_state() -> Any:
    turn_wedged.reset()
    pending_inputs.reset_for_tests()
    yield
    turn_wedged.reset()
    pending_inputs.reset_for_tests()


def test_env_threshold_and_interval_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", raising=False)
    monkeypatch.delenv("OMNIGENT_TURN_WEDGED_SWEEP_INTERVAL_S", raising=False)
    assert turn_wedged.turn_wedged_threshold_s() == 900.0
    assert turn_wedged.turn_wedged_sweep_interval_s() == 30.0

    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", "120")
    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_SWEEP_INTERVAL_S", "5")
    assert turn_wedged.turn_wedged_threshold_s() == 120.0
    assert turn_wedged.turn_wedged_sweep_interval_s() == 5.0

    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", "invalid")
    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_SWEEP_INTERVAL_S", "0.01")
    assert turn_wedged.turn_wedged_threshold_s() == 900.0
    assert turn_wedged.turn_wedged_sweep_interval_s() == 0.1


def test_no_false_positives_for_fresh_idle_message_or_active_turn() -> None:
    sid = "a" * 32
    base = 1_700_000_000.0

    # Idle session whose last activity was 2 hours ago, receiving a brand new input.
    turn_wedged.record_pending_input(sid, now=base)
    assert (
        turn_wedged.evaluate_session(
            sid,
            pending_inputs_count=1,
            last_activity_at=base - 7200.0,
            status="idle",
            now=base + 10.0,
            threshold_s=900.0,
            publish=False,
        )
        is None
    )

    # Once the idle session's queued input itself sits unconsumed past threshold -> wedged.
    wedged = turn_wedged.evaluate_session(
        sid,
        pending_inputs_count=1,
        last_activity_at=base - 7200.0,
        status="idle",
        now=base + 901.0,
        threshold_s=900.0,
        publish=False,
    )
    assert wedged is not None
    assert wedged.pending_inputs_count == 1

    # Active long turn with recent item/tool activity -> NOT wedged.
    sid_active = "b" * 32
    turn_wedged.record_pending_input(sid_active, now=base)
    turn_wedged.record_activity(sid_active, now=base + 880.0)
    assert (
        turn_wedged.evaluate_session(
            sid_active,
            pending_inputs_count=2,
            last_activity_at=base - 3600.0,
            status="running",
            now=base + 900.0,
            threshold_s=900.0,
            publish=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_emits_once_per_episode_and_clears_on_activity_or_drain() -> None:
    sid = "c" * 32
    base = 1_700_000_000.0
    events: list[dict[str, Any]] = []
    event_received = asyncio.Event()

    async def _collect() -> None:
        async for evt in session_stream.subscribe(sid):
            events.append(evt)
            if evt.get("type") == "session.turn_wedged":
                event_received.set()

    sub = asyncio.create_task(_collect())
    await asyncio.sleep(0)
    try:
        turn_wedged.record_pending_input(sid, now=base)
        first = turn_wedged.evaluate_session(
            sid,
            pending_inputs_count=1,
            last_activity_at=base - 100.0,
            status="running",
            now=base + 900.0,
            threshold_s=900.0,
            publish=True,
        )
        assert first is not None
        assert first.detected_at == base + 900.0

        # Repeated evaluation updates metrics without emitting a second SSE event.
        second = turn_wedged.evaluate_session(
            sid,
            pending_inputs_count=2,
            last_activity_at=base - 100.0,
            status="running",
            now=base + 960.0,
            threshold_s=900.0,
            publish=True,
        )
        assert second is not None
        assert second.detected_at == first.detected_at
        assert second.pending_inputs_count == 2
        assert second.inactivity_seconds == pytest.approx(1060.0)

        await asyncio.wait_for(event_received.wait(), timeout=2.0)
        wedged_events = [e for e in events if e.get("type") == "session.turn_wedged"]
        assert len(wedged_events) == 1
        adapter: TypeAdapter[ServerStreamEvent] = TypeAdapter(ServerStreamEvent)
        parsed = adapter.validate_python(wedged_events[0])
        assert parsed.type == "session.turn_wedged"

        # Activity clears the wedged episode.
        event_received.clear()
        turn_wedged.record_activity(sid, now=base + 970.0)
        assert (
            turn_wedged.evaluate_session(
                sid,
                pending_inputs_count=2,
                last_activity_at=base - 100.0,
                status="running",
                now=base + 980.0,
                threshold_s=900.0,
                publish=True,
            )
            is None
        )

        # A subsequent stall starts a new episode and emits once more.
        third = turn_wedged.evaluate_session(
            sid,
            pending_inputs_count=2,
            last_activity_at=base - 100.0,
            status="running",
            now=base + 1900.0,
            threshold_s=900.0,
            publish=True,
        )
        assert third is not None
        assert third.detected_at == base + 1900.0

        await asyncio.wait_for(event_received.wait(), timeout=2.0)
        wedged_events = [e for e in events if e.get("type") == "session.turn_wedged"]
        assert len(wedged_events) == 2

        # Draining the queue clears wedged state.
        assert (
            turn_wedged.evaluate_session(
                sid,
                pending_inputs_count=0,
                last_activity_at=base - 100.0,
                status="running",
                now=base + 1910.0,
                threshold_s=900.0,
                publish=True,
            )
            is None
        )
    finally:
        sub.cancel()
        session_stream.close(sid)


@pytest.mark.asyncio
async def test_session_endpoint_exposes_pending_inputs_count_and_turn_wedged(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = await create_test_session(client, name="wedged-endpoint")
    sid = session["id"]

    # Initially zero pending inputs and not wedged.
    snap = (await client.get(f"/v1/sessions/{sid}")).json()
    assert snap["pending_inputs_count"] == 0
    assert snap["turn_wedged"] is None

    # Queue an input while running and set a tiny threshold so inactivity crosses it.
    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", "1.0")
    pid = pending_inputs.record(sid, [{"type": "input_text", "text": "hello?"}])
    turn_wedged.record_pending_input(sid, now=time.time() - 5.0)
    _sessions_common._session_status_cache[sid] = "running"
    try:
        # Ensure persisted updated_at is older than 1s via a short real wait only if needed:
        # instead, backdate updated_at directly? Even simpler, set threshold to 0.0!
        monkeypatch.setenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", "0.0")
        snap_wedged = (await client.get(f"/v1/sessions/{sid}")).json()
        assert snap_wedged["pending_inputs_count"] == 1
        assert snap_wedged["turn_wedged"] is not None
        assert snap_wedged["turn_wedged"]["pending_inputs_count"] == 1
        assert snap_wedged["turn_wedged"]["threshold_seconds"] == 0.0

        # Resolve the pending input -> clears count and wedged state.
        pending_inputs.resolve(sid, pid)
        turn_wedged.clear_pending_if_empty(sid)
        snap_cleared = (await client.get(f"/v1/sessions/{sid}")).json()
        assert snap_cleared["pending_inputs_count"] == 0
        assert snap_cleared["turn_wedged"] is None
    finally:
        _sessions_common._session_status_cache.pop(sid, None)


def test_sweep_once_detects_in_memory_and_durable_pending_inputs(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    now = time.time()

    mem_conv = store.create_conversation(title="in-mem-wedged")
    store.set_session_live_status(mem_conv.id, "running")
    pending_inputs.record(mem_conv.id, [{"type": "input_text", "text": "ping"}])
    turn_wedged.record_pending_input(mem_conv.id, now=now)

    durable_conv = store.create_conversation(title="durable-wedged")
    store.set_session_live_status(durable_conv.id, "running")
    store.append(
        durable_conv.id,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "boot"}]),
            )
        ],
    )
    turn_wedged.record_pending_input(durable_conv.id, now=now)

    archived_conv = store.create_conversation(title="archived-skip")
    store.update_conversation(archived_conv.id, archived=True)
    pending_inputs.record(archived_conv.id, [{"type": "input_text", "text": "ignored"}])

    newly = turn_wedged.sweep_once(store, now=now + 1000.0, threshold_s=900.0)
    assert set(newly) == {mem_conv.id, durable_conv.id}

    # Second sweep for same episode does not re-report.
    assert turn_wedged.sweep_once(store, now=now + 1100.0, threshold_s=900.0) == []


def test_evaluate_session_running_or_waiting_wedges_even_with_fresh_pending_input() -> None:
    base = 1_700_000_000.0
    for status in ("running", "waiting"):
        sid = f"{status}_" + "a" * 24
        turn_wedged.record_pending_input(sid, now=base)
        info = turn_wedged.evaluate_session(
            sid,
            pending_inputs_count=1,
            last_activity_at=base - 1000.0,
            status=status,
            now=base + 5.0,
            threshold_s=900.0,
            oldest_pending_at=base,
            publish=False,
        )
        assert info is not None
        assert info.inactivity_seconds == pytest.approx(1005.0)

    # Control: an idle session with identical timestamps must NOT wedge yet.
    idle_sid = "idle_" + "b" * 27
    turn_wedged.record_pending_input(idle_sid, now=base)
    assert (
        turn_wedged.evaluate_session(
            idle_sid,
            pending_inputs_count=1,
            last_activity_at=base - 1000.0,
            status="idle",
            now=base + 5.0,
            threshold_s=900.0,
            oldest_pending_at=base,
            publish=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_watchdog_loop_sweeps_and_publishes_turn_wedged_event(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="watchdog-loop-session")
    pending_inputs.record(conv.id, [{"type": "input_text", "text": "stuck"}])
    turn_wedged.record_pending_input(conv.id, now=0.0)
    monkeypatch.setattr(turn_wedged, "_MIN_SWEEP_INTERVAL_S", 0.01)
    monkeypatch.setattr(turn_wedged, "turn_wedged_threshold_s", lambda: 0.0)

    events: list[dict[str, Any]] = []
    event_received = asyncio.Event()

    async def _collect() -> None:
        async for evt in session_stream.subscribe(conv.id):
            events.append(evt)
            if evt.get("type") == "session.turn_wedged":
                event_received.set()

    sub = asyncio.create_task(_collect())
    await asyncio.sleep(0)
    task = asyncio.create_task(turn_wedged.run_watchdog_loop(store, interval_s=0.02))
    try:
        await asyncio.wait_for(event_received.wait(), timeout=2.0)
        wedged_events = [e for e in events if e.get("type") == "session.turn_wedged"]
        assert len(wedged_events) == 1
        assert wedged_events[0]["session_id"] == conv.id
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        sub.cancel()
        session_stream.close(conv.id)


@pytest.mark.asyncio
async def test_relay_runner_stream_records_activity_preventing_false_wedge(
    db_uri: str,
) -> None:
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="relay-activity")

    def _stream_handler(_request: httpx.Request) -> httpx.Response:
        body = (
            'data: {"type": "response.output_text.delta", "delta": "progress"}\n\ndata: [DONE]\n\n'
        )
        return httpx.Response(200, content=body.encode("utf-8"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_stream_handler), base_url="http://runner.invalid"
    ) as runner_client:
        await _relay_runner_stream_once(conv.id, runner_client, store, runner_id="runner-1")

    assert (
        turn_wedged.evaluate_session(
            conv.id,
            pending_inputs_count=1,
            last_activity_at=0.0,
            status="running",
            threshold_s=60.0,
            oldest_pending_at=0.0,
            publish=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_publish_persisted_external_item_records_activity_preventing_false_wedge(
    db_uri: str,
) -> None:
    from omnigent.server.routes._sessions.orchestration import _publish_persisted_external_item
    from omnigent.server.schemas import SessionEventInput

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="external-item-activity")
    items = store.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_ext_1",
                status="completed",
                data=MessageData(
                    role="assistant",
                    agent="assistant",
                    content=[{"type": "output_text", "text": "hello"}],
                ),
            )
        ],
    )
    await _publish_persisted_external_item(
        conv.id,
        SessionEventInput(type="external_conversation_item", data={}),
        items[0],
        store,
    )

    assert (
        turn_wedged.evaluate_session(
            conv.id,
            pending_inputs_count=1,
            last_activity_at=0.0,
            status="running",
            threshold_s=60.0,
            oldest_pending_at=0.0,
            publish=False,
        )
        is None
    )


@pytest.mark.asyncio
async def test_get_session_snapshot_recounts_startup_inputs_for_turn_wedged(
    app: Any,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.startup_inputs import STARTUP_LABEL

    monkeypatch.setenv("OMNIGENT_TURN_WEDGED_THRESHOLD_S", "0")
    session = await create_test_session(client, name="startup-recount")
    session_id = session["id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session_id, {STARTUP_LABEL: "1"})
    _sessions_common._session_status_cache[session_id] = "running"

    class _StubStartupInputs:
        async def snapshot(self, sid: str) -> tuple[list[dict[str, Any]], list[Any]]:
            assert sid == session_id
            return (
                [
                    {
                        "pending_id": "pending_startup_only",
                        "content": [{"type": "input_text", "text": "boot prompt"}],
                    }
                ],
                [],
            )

    previous_startup = getattr(app.state, "startup_inputs", None)
    app.state.startup_inputs = _StubStartupInputs()
    try:
        resp = await client.get(f"/v1/sessions/{session_id}")
        assert resp.status_code == 200
        body = resp.json()
        assert body["pending_inputs_count"] == 1
        assert body["turn_wedged"] is not None
        assert body["turn_wedged"]["pending_inputs_count"] == 1
    finally:
        app.state.startup_inputs = previous_startup
        _sessions_common._session_status_cache.pop(session_id, None)


@pytest.mark.asyncio
async def test_sweep_once_sweeps_non_default_workspaces(db_uri: str) -> None:
    from omnigent.db.db_models import workspace_scope

    store = SqlAlchemyConversationStore(db_uri)
    now = time.time()

    with workspace_scope(42):
        conv = store.create_conversation(title="tenant-42-session")
        pending_inputs.record(conv.id, [{"type": "input_text", "text": "queued in tenant 42"}])
        turn_wedged.record_pending_input(conv.id, now=now)

    events: list[dict[str, Any]] = []
    event_received = asyncio.Event()

    async def _collect() -> None:
        with workspace_scope(42):
            async for evt in session_stream.subscribe(conv.id):
                events.append(evt)
                if evt.get("type") == "session.turn_wedged":
                    event_received.set()

    sub = asyncio.create_task(_collect())
    await asyncio.sleep(0)
    try:
        # Sweep from default workspace 0 must still detect and publish in workspace 42.
        newly = turn_wedged.sweep_once(store, now=now + 1000.0, threshold_s=900.0)
        assert conv.id in newly
        await asyncio.wait_for(event_received.wait(), timeout=2.0)
        wedged_events = [e for e in events if e.get("type") == "session.turn_wedged"]
        assert len(wedged_events) == 1
        assert wedged_events[0]["session_id"] == conv.id
    finally:
        sub.cancel()
        with workspace_scope(42):
            session_stream.close(conv.id)
