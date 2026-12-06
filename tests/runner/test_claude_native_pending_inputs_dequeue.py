"""Regression tests for idle claude-native pending-input dequeue and timeout cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.runner import app as runner_app
from omnigent.runner.native.orchestration import _session_labels_for_runner_spawn
from omnigent.runner.native_controls import ingest_ticket_scope
from omnigent.runner.server_restart_retry import ServerRestartRetryClient
from omnigent.runner.transports.ws_tunnel.frames import HelloFrame
from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
from omnigent.runner.transports.ws_tunnel.transport import WSTunnelTransport
from omnigent.runtime import pending_inputs
from omnigent.server.routes._sessions import orchestration as server_orchestration
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store import Conversation
from tests.runner.test_claude_pending_prompt_queue import _build_app, _message, _runner_client


class _ConnectTimeoutTransport(httpx.AsyncBaseTransport):
    """Transport that always fails connect and counts attempts."""

    def __init__(self) -> None:
        self.attempts = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.attempts += 1
        raise httpx.ConnectTimeout("connect timed out", request=request)


class _NoopWS:
    """Minimal WebSocket double for TunnelRegistry tests."""

    async def send_text(self, data: str) -> None:
        pass

    async def receive_text(self) -> str:
        return await asyncio.Future()


def _dispatched_texts(harness: Any) -> list[str]:
    return [body["content"][-1]["content"][0]["text"] for body in harness.posted_bodies]


def _hello() -> HelloFrame:
    return HelloFrame(
        runner_version="0.1.0",
        frame_protocol_version=1,
        harnesses=["claude-native"],
        envs=[],
    )


@pytest.mark.asyncio
async def test_session_labels_for_runner_spawn_fails_fast_through_retry_client() -> None:
    """Best-effort label lookup must not trigger ServerRestartRetryClient's 120s retry loop."""
    transport = _ConnectTimeoutTransport()
    sleeps: list[float] = []

    async def _sleep(seconds: float) -> None:
        sleeps.append(seconds)

    async with ServerRestartRetryClient(
        transport=transport,
        base_url="https://example.invalid",
        retry_window_s=120.0,
        sleep=_sleep,
    ) as client:
        labels = await _session_labels_for_runner_spawn(
            server_client=client,
            session_id="conv_label_fail_fast",
        )

    assert labels == {}
    assert transport.attempts == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_session_labels_for_runner_spawn_supports_narrow_client_doubles() -> None:
    """Clients that do not subclass httpx.AsyncClient are called without extensions."""

    class _NarrowClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, float | None]] = []

        async def get(self, path: str, *, timeout: float | None = None) -> httpx.Response:
            self.calls.append((path, timeout))
            return httpx.Response(200, json={"labels": {"k": "v"}})

    client = _NarrowClient()
    labels = await _session_labels_for_runner_spawn(
        server_client=client,
        session_id="conv_narrow",
    )
    assert labels == {"k": "v"}
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_idle_claude_native_message_starts_turn_when_default_executor_is_saturated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A backed-up default runner executor must not wedge claude-native prompt checks."""
    app, harness = _build_app()
    sid = uuid.uuid4().hex
    prompt_threads: list[str] = []

    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def bridge_id(**_: Any) -> str:
        return "isolated-bridge"

    def inspect_prompt(_bridge_dir: Path) -> bool:
        prompt_threads.append(threading.current_thread().name)
        return False

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(runner_app, "_claude_native_bridge_id_for_session", bridge_id)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_native_bridge, "has_pending_user_prompt", inspect_prompt)

    # Saturate a 1-worker default loop executor so any asyncio.to_thread call would hang.
    loop = asyncio.get_running_loop()
    blocker = threading.Event()
    started = threading.Event()
    saturated_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="saturated-default")
    previous_executor = getattr(loop, "_default_executor", None)

    def _hog_worker() -> None:
        started.set()
        blocker.wait(timeout=5.0)

    hog_future = saturated_pool.submit(_hog_worker)
    assert started.wait(timeout=2.0)
    loop.set_default_executor(saturated_pool)
    try:
        async with _runner_client(app) as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
            )
            assert created.status_code == 201
            resp = await asyncio.wait_for(
                client.post(f"/v1/sessions/{sid}/events", json=_message("hello")),
                timeout=3.0,
            )
            assert resp.status_code == 202
            assert resp.json()["status"] == "accepted"
            assert prompt_threads
            assert prompt_threads[0].startswith("runner-native-prompt_")
            # Wait for the background turn to dispatch.
            active_task = app.state.active_turns.get(sid)
            if active_task is not None:
                await asyncio.wait_for(active_task, timeout=3.0)
            assert _dispatched_texts(harness) == ["hello"]
    finally:
        blocker.set()
        hog_future.result(timeout=5.0)
        if previous_executor is not None:
            loop.set_default_executor(previous_executor)
        saturated_pool.shutdown(wait=True)


@pytest.mark.asyncio
async def test_claude_prompt_check_timeout_does_not_wedge_post_session_events_or_drain(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stalled prompt check times out instead of holding the ingest gate forever."""
    app, harness = _build_app()
    sid = uuid.uuid4().hex
    release_probe = threading.Event()

    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def bridge_id(**_: Any) -> str:
        return "stalled-bridge"

    def stalled_prompt(_bridge_dir: Path) -> bool:
        release_probe.wait(timeout=5.0)
        return False

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(runner_app, "_claude_native_bridge_id_for_session", bridge_id)
    monkeypatch.setattr(runner_app, "_CLAUDE_PENDING_PROMPT_CHECK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(runner_app, "_CLAUDE_PENDING_PROMPT_POLL_S", 0.01)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_native_bridge, "has_pending_user_prompt", stalled_prompt)

    try:
        async with _runner_client(app) as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
            )
            assert created.status_code == 201
            resp = await asyncio.wait_for(
                client.post(f"/v1/sessions/{sid}/events", json=_message("after-timeout")),
                timeout=2.0,
            )
            assert resp.status_code == 202
            assert resp.json()["status"] == "accepted"
            active_task = app.state.active_turns.get(sid)
            if active_task is not None:
                await asyncio.wait_for(active_task, timeout=2.0)
            assert _dispatched_texts(harness) == ["after-timeout"]
    finally:
        release_probe.set()


@pytest.mark.asyncio
async def test_drain_next_turn_hands_off_to_waiter_when_prompt_check_times_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A timed-out prompt check during _drain_next_turn starts the waiter and frees the gate."""
    app, harness = _build_app()
    sid = uuid.uuid4().hex
    release_first_probe = threading.Event()
    calls = 0

    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def bridge_id(**_: Any) -> str:
        return "drain-timeout-bridge"

    def flaky_prompt(_bridge_dir: Path) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            release_first_probe.wait(timeout=5.0)
            return False
        return False

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(runner_app, "_claude_native_bridge_id_for_session", bridge_id)
    monkeypatch.setattr(runner_app, "_CLAUDE_PENDING_PROMPT_CHECK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(runner_app, "_CLAUDE_PENDING_PROMPT_POLL_S", 0.01)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_native_bridge, "has_pending_user_prompt", flaky_prompt)

    try:
        async with _runner_client(app) as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
            )
            assert created.status_code == 201
            app.state.session_message_buffers[sid] = [_message("queued-item")]
            await asyncio.wait_for(app.state.check_and_start_next_turn(sid), timeout=2.0)
            # First probe timed out, so _drain_next_turn handed off to the waiter.
            assert sid in app.state.claude_prompt_waiters
            # Waiter retries on the next poll (calls == 2) and dispatches the buffered item.
            async with asyncio.timeout(3.0):
                while _dispatched_texts(harness) != ["queued-item"]:
                    await asyncio.sleep(0.01)
    finally:
        release_first_probe.set()
        waiter = app.state.claude_prompt_waiters.get(sid)
        if waiter is not None:
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter


@pytest.mark.asyncio
async def test_cancelled_post_session_events_waiter_does_not_wedge_subsequent_messages(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cancelling a queued post_session_events request retires its ingest ticket."""
    app, harness = _build_app()
    sid = uuid.uuid4().hex
    first_in_lookup = asyncio.Event()
    release_first_lookup = asyncio.Event()
    lookup_count = 0

    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def gated_bridge_id(**_: Any) -> str:
        nonlocal lookup_count
        lookup_count += 1
        if lookup_count == 1:
            first_in_lookup.set()
            await release_first_lookup.wait()
        return "cancel-retire-bridge"

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(runner_app, "_claude_native_bridge_id_for_session", gated_bridge_id)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_native_bridge, "has_pending_user_prompt", lambda _: False)

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201

        req1 = asyncio.create_task(
            client.post(f"/v1/sessions/{sid}/events", json=_message("first"))
        )
        await asyncio.wait_for(first_in_lookup.wait(), timeout=2.0)

        # req2 and req3 both queue on the ingest gate behind req1.
        req2 = asyncio.create_task(
            client.post(f"/v1/sessions/{sid}/events", json=_message("second-cancelled"))
        )
        await asyncio.sleep(0.02)
        req3 = asyncio.create_task(
            client.post(f"/v1/sessions/{sid}/events", json=_message("third-must-proceed"))
        )
        await asyncio.sleep(0.02)

        req2.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await req2

        release_first_lookup.set()
        resp1 = await asyncio.wait_for(req1, timeout=2.0)
        resp3 = await asyncio.wait_for(req3, timeout=2.0)
        assert resp1.status_code == 202
        assert resp3.status_code == 202
        async with asyncio.timeout(3.0):
            while len(harness.posted_bodies) < 2:
                await asyncio.sleep(0.01)
        assert _dispatched_texts(harness) == ["first", "third-must-proceed"]


@pytest.mark.asyncio
async def test_ingest_ticket_scope_retires_cancelled_waiter_so_next_message_runs() -> None:
    """Cancelling a queued waiter must retire its ticket instead of deadlocking the session."""
    ingest_cond: dict[str, asyncio.Condition] = {}
    ingest_next_seq: dict[str, int] = {}
    ingest_now_serving: dict[str, int] = {}
    background_tasks: set[asyncio.Task[Any]] = set()
    conv_id = "conv_ticket_cancel"

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    third_entered = asyncio.Event()

    async def first() -> None:
        async with ingest_ticket_scope(
            conv_id,
            ingest_cond=ingest_cond,
            ingest_next_seq=ingest_next_seq,
            ingest_now_serving=ingest_now_serving,
            background_tasks=background_tasks,
        ) as active:
            assert active is True
            first_entered.set()
            await release_first.wait()

    async def second() -> None:
        async with ingest_ticket_scope(
            conv_id,
            ingest_cond=ingest_cond,
            ingest_next_seq=ingest_next_seq,
            ingest_now_serving=ingest_now_serving,
            background_tasks=background_tasks,
        ) as active:
            assert active is True

    async def third() -> None:
        async with ingest_ticket_scope(
            conv_id,
            ingest_cond=ingest_cond,
            ingest_next_seq=ingest_next_seq,
            ingest_now_serving=ingest_now_serving,
            background_tasks=background_tasks,
        ) as active:
            assert active is True
            third_entered.set()

    t1 = asyncio.create_task(first())
    await asyncio.wait_for(first_entered.wait(), timeout=1.0)
    t2 = asyncio.create_task(second())
    await asyncio.sleep(0)
    t3 = asyncio.create_task(third())
    await asyncio.sleep(0)

    # Cancel the middle waiter while it is parked in _cond.wait().
    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2

    release_first.set()
    await asyncio.wait_for(t1, timeout=1.0)
    await asyncio.wait_for(t3, timeout=1.0)
    assert third_entered.is_set()
    if background_tasks:
        await asyncio.wait_for(asyncio.gather(*list(background_tasks)), timeout=1.0)
    assert ingest_now_serving[conv_id] == 3


@pytest.mark.asyncio
async def test_forward_native_terminal_message_times_out_over_ws_tunnel_and_clears_pending_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung runner over WSTunnelTransport times out cleanly and clears pending inputs."""
    reg = TunnelRegistry()
    session = reg.register("r1", _NoopWS(), _hello())
    sid = f"conv_{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(server_orchestration, "_CLAUDE_NATIVE_MESSAGE_TIMEOUT_S", 0.05)

    conv = Conversation(
        id=sid,
        root_conversation_id=sid,
        title="Test",
        created_at=0,
        updated_at=0,
        agent_id="agent_1",
        labels={"omnigent.wrapper": "claude-code-native-ui"},
    )
    content = [{"type": "input_text", "text": "ping"}]
    body = SessionEventInput(
        type="message",
        data={"role": "user", "content": content},
    )
    pending_id = pending_inputs.record(sid, content)
    forwarded = False
    try:
        async with httpx.AsyncClient(
            transport=WSTunnelTransport(reg, "r1"),
            base_url="http://runner",
            timeout=httpx.Timeout(5.0, read=None),
        ) as runner_client:
            with pytest.raises(HTTPException) as exc_info:
                try:
                    await server_orchestration._forward_native_terminal_message(
                        runner_client,
                        sid,
                        conv,
                        body,
                    )
                    forwarded = True
                finally:
                    if not forwarded:
                        pending_inputs.resolve(sid, pending_id)
        assert exc_info.value.status_code == 502
        assert pending_inputs.snapshot_for(sid) == []
        assert not session.in_flight
        frames: list[str] = []
        while not session.outbound_queue.empty():
            frames.append(session.outbound_queue.get_nowait().data)
        assert any('"kind": "request.cancel"' in frame for frame in frames)
    finally:
        with contextlib.suppress(Exception):
            pending_inputs.resolve(sid, pending_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_probe", ["has_pending_user_prompt", "terminal_dialog_pending"])
async def test_steer_active_turn_prompt_check_timeout_returns_409(
    stalled_probe: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stalled prompt or dialog probe in steer_active_turn times out and returns 409."""
    app, _harness = _build_app()
    sid = uuid.uuid4().hex
    release_probe = threading.Event()
    injected: list[str] = []

    async def skip_terminal_launch(*_args: Any, **_kwargs: Any) -> bool:
        return True

    async def bridge_id(**_: Any) -> str:
        return f"steer-timeout-{stalled_probe}"

    def stalled(_bridge_dir: Path) -> bool:
        release_probe.wait(timeout=5.0)
        return False

    def fast_false(_bridge_dir: Path) -> bool:
        return False

    def record_inject(_bridge_dir: Path, *, content: str, timeout_s: float = 5.0) -> None:
        del timeout_s
        injected.append(content)

    monkeypatch.setattr(runner_app, "_launch_native_terminal", skip_terminal_launch)
    monkeypatch.setattr(runner_app, "_claude_native_bridge_id_for_session", bridge_id)
    monkeypatch.setattr(runner_app, "_CLAUDE_PENDING_PROMPT_CHECK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(
        claude_native_bridge,
        "has_pending_user_prompt",
        stalled if stalled_probe == "has_pending_user_prompt" else fast_false,
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "terminal_dialog_pending",
        stalled if stalled_probe == "terminal_dialog_pending" else fast_false,
    )
    monkeypatch.setattr(claude_native_bridge, "inject_user_message", record_inject)

    try:
        async with _runner_client(app) as client:
            created = await client.post(
                "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
            )
            assert created.status_code == 201
            app.state.native_pane_status[sid] = "running"

            resp = await asyncio.wait_for(
                client.post(
                    f"/v1/sessions/{sid}/events",
                    json={
                        "type": "steer_active_turn",
                        "content": [{"type": "input_text", "text": "steer while stalled"}],
                    },
                ),
                timeout=2.0,
            )
            assert resp.status_code == 409
            assert resp.json()["error"] == "no_active_turn"
            assert injected == []
    finally:
        release_probe.set()
