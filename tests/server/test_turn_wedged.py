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
