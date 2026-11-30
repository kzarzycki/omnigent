"""Unit tests for antigravity-native between-turns auto-compact monitoring and TUI injection."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.antigravity_native import reader as agy_reader


def _user_step(text: str, *, step_idx: int, execution_id: str) -> dict[str, object]:
    return {
        "type": "CORTEX_STEP_TYPE_USER_INPUT",
        "status": "CORTEX_STEP_STATUS_DONE",
        "metadata": {
            "executionId": execution_id,
            "sourceTrajectoryStepInfo": {
                "trajectoryId": "traj-1",
                "stepIndex": step_idx,
            },
        },
        "userInput": {"userResponse": text},
    }


def _planner_step(
    *,
    step_idx: int,
    input_tokens: int,
    cache_read_tokens: int = 0,
    cache_creation_tokens: int = 0,
    status: str = "CORTEX_STEP_STATUS_DONE",
    with_tool_call: bool = False,
    response: str = "done",
) -> dict[str, object]:
    usage: dict[str, object] = {
        "inputTokens": str(input_tokens),
        "outputTokens": "100",
    }
    if cache_read_tokens:
        usage["cacheReadTokens"] = str(cache_read_tokens)
    if cache_creation_tokens:
        usage["cacheCreationTokens"] = str(cache_creation_tokens)
    planner_body: dict[str, object] = {}
    if with_tool_call:
        planner_body["toolCalls"] = [
            {"id": f"call_{step_idx}", "name": "run_command", "argumentsJson": "{}"}
        ]
    elif status == "CORTEX_STEP_STATUS_DONE":
        planner_body["response"] = response
    return {
        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
        "status": status,
        "metadata": {
            "executionId": f"exec-{step_idx}",
            "modelUsage": usage,
            "sourceTrajectoryStepInfo": {
                "trajectoryId": "traj-1",
                "stepIndex": step_idx,
            },
        },
        "plannerResponse": planner_body,
    }


def _make_mock_client() -> httpx.AsyncClient:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://testserver",
    )


async def _noop_interaction(_cascade_id: str, _port: int, _pending: Any) -> None:
    return None


# ---------------------------------------------------------------------------
# Context token parsing
# ---------------------------------------------------------------------------


def test_context_tokens_from_step_sums_input_and_cache_tokens() -> None:
    step = _planner_step(
        step_idx=1,
        input_tokens=10_000,
        cache_read_tokens=210_000,
        cache_creation_tokens=5_000,
    )
    assert agy_reader._context_tokens_from_step(step) == 225_000

    # Non-DONE planner steps and USER_INPUT steps return None.
    generating = _planner_step(
        step_idx=2,
        input_tokens=50_000,
        status="CORTEX_STEP_STATUS_GENERATING",
    )
    assert agy_reader._context_tokens_from_step(generating) is None
    assert agy_reader._context_tokens_from_step(
        _user_step("hi", step_idx=0, execution_id="e0")
    ) is (None)


# ---------------------------------------------------------------------------
# TUI slash command injection guardrails
# ---------------------------------------------------------------------------


def test_inject_slash_command_via_tui_sends_when_idle_and_refuses_when_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    agy_bridge.write_tmux_target(
        bridge_dir, socket_path=Path("/tmp/fake.sock"), tmux_target="0:0.0"
    )

    sent_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(agy_bridge, "_session_alive", lambda _s, _t: True)
    monkeypatch.setattr(agy_bridge, "_run_tmux", lambda _s, *args: sent_calls.append(args))
    monkeypatch.setattr(agy_bridge.time, "sleep", lambda _s: None)

    # Active turn footer -> refuses immediately without sending any keystrokes.
    monkeypatch.setattr(agy_bridge, "_capture_pane", lambda _s, _t: "working... esc to cancel")
    assert agy_bridge.inject_slash_command_via_tui(bridge_dir, command="/compact") is False
    assert sent_calls == []

    # Idle footer -> clears draft, types /compact literally, presses Enter.
    monkeypatch.setattr(agy_bridge, "_capture_pane", lambda _s, _t: "> \n? for shortcuts")
    assert agy_bridge.inject_slash_command_via_tui(bridge_dir, command="/compact") is True
    assert sent_calls == [
        ("send-keys", "-t", "0:0.0", "C-a"),
        ("send-keys", "-t", "0:0.0", "C-k"),
        ("send-keys", "-l", "-t", "0:0.0", "/compact"),
        ("send-keys", "-t", "0:0.0", "Enter"),
    ]


def test_inject_slash_command_via_tui_rejects_invalid_commands(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="start with '/'"):
        agy_bridge.inject_slash_command_via_tui(tmp_path, command="compact")
    with pytest.raises(ValueError, match="control bytes"):
        agy_bridge.inject_slash_command_via_tui(tmp_path, command="/compact\n")


# ---------------------------------------------------------------------------
# Reader between-turns auto-compact triggers, cooldown, and no-loop guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reader_triggers_autocompact_only_between_turns_and_never_loops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    compact_calls: list[float] = []

    async def _on_autocompact() -> bool:
        compact_calls.append(now[0])
        return True

    state = agy_reader._ReaderState(
        seen=set(),
        interacted=set(),
        autocompact_tokens=200_000,
        on_autocompact=_on_autocompact,
        autocompact_cooldown_s=60.0,
        monotonic_clock=lambda: now[0],
    )

    batches: list[list[dict[str, object]]] = [
        # Batch 1: turn starts + intermediate tool call exceeds cap -> STILL ACTIVE, must NOT fire.
        [
            _user_step("analyze repo", step_idx=0, execution_id="e0"),
            _planner_step(
                step_idx=1, input_tokens=20_000, cache_read_tokens=210_000, with_tool_call=True
            ),
        ],
        # Batch 2: final answer closes turn at 240k >= 200k -> IDLE, must fire ONCE.
        [
            _user_step("analyze repo", step_idx=0, execution_id="e0"),
            _planner_step(
                step_idx=1, input_tokens=20_000, cache_read_tokens=210_000, with_tool_call=True
            ),
            _planner_step(step_idx=2, input_tokens=30_000, cache_read_tokens=210_000),
        ],
        # Batch 3: another turn completes STILL above cap (220k) -> disarmed, must NOT loop!
        [
            _user_step("analyze repo", step_idx=0, execution_id="e0"),
            _planner_step(
                step_idx=1, input_tokens=20_000, cache_read_tokens=210_000, with_tool_call=True
            ),
            _planner_step(step_idx=2, input_tokens=30_000, cache_read_tokens=210_000),
            _user_step("follow up", step_idx=3, execution_id="e3"),
            _planner_step(step_idx=4, input_tokens=20_000, cache_read_tokens=200_000),
        ],
        # Batch 4: context drops below cap (50k) -> re-arms!
        [
            _user_step("after compact", step_idx=5, execution_id="e5"),
            _planner_step(step_idx=6, input_tokens=10_000, cache_read_tokens=40_000),
        ],
        # Batch 5: crosses cap again (250k) ONLY 10s later -> blocked by 60s cooldown!
        [
            _user_step("grow fast", step_idx=7, execution_id="e7"),
            _planner_step(step_idx=8, input_tokens=50_000, cache_read_tokens=200_000),
        ],
        # Batch 6: drops below cap again, then after cooldown expires, crosses cap -> fires again!
        [
            _user_step("dip", step_idx=9, execution_id="e9"),
            _planner_step(step_idx=10, input_tokens=10_000, cache_read_tokens=40_000),
        ],
        [
            _user_step("cross after cooldown", step_idx=11, execution_id="e11"),
            _planner_step(step_idx=12, input_tokens=40_000, cache_read_tokens=200_000),
        ],
    ]
    poll_idx = [0]

    def _fake_get_steps(_port: int, _cascade_id: str) -> list[dict[str, object]]:
        idx = poll_idx[0]
        poll_idx[0] += 1
        if idx == 4:
            now[0] = 1010.0  # within 60s cooldown
        elif idx == 6:
            now[0] = 1100.0  # past 60s cooldown
        return batches[idx]

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(agy_reader, "get_trajectory_steps", _fake_get_steps)
    monkeypatch.setattr(agy_reader, "_sleep", _no_sleep)

    async with _make_mock_client() as client:
        await agy_reader._poll_loop(
            port=12345,
            cascade_id="cascade-1",
            client=client,
            session_id="conv-1",
            on_pending_interaction=_noop_interaction,
            state=state,
            poll_interval_s=0.01,
            stop=lambda: poll_idx[0] >= len(batches),
        )

    assert compact_calls == [1000.0, 1100.0]


@pytest.mark.asyncio
async def test_reader_skips_autocompact_on_unset_error_compact_turn_and_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    async def _on_autocompact() -> bool:
        calls.append(1)
        return True

    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(agy_reader, "_sleep", _no_sleep)

    async with _make_mock_client() as client:
        # 1. Unset cap never fires.
        state_unset = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=None,
            on_autocompact=_on_autocompact,
        )
        for step in (
            _user_step("hi", step_idx=0, execution_id="u0"),
            _planner_step(step_idx=1, input_tokens=500_000),
        ):
            await agy_reader._process_committed_step(
                step,
                client=client,
                session_id="conv-1",
                cascade_id="c1",
                state=state_unset,
                on_pending_interaction=_noop_interaction,
            )
        assert (
            await agy_reader._maybe_trigger_autocompact(
                state=state_unset, session_id="conv-1", cascade_id="c1"
            )
            is False
        )

        # 2. /compact turn itself never re-triggers auto-compact.
        state_compact_turn = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=200_000,
            on_autocompact=_on_autocompact,
        )
        for step in (
            _user_step("/compact", step_idx=0, execution_id="u1"),
            _planner_step(step_idx=1, input_tokens=250_000),
        ):
            await agy_reader._process_committed_step(
                step,
                client=client,
                session_id="conv-1",
                cascade_id="c1",
                state=state_compact_turn,
                on_pending_interaction=_noop_interaction,
            )
        assert (
            await agy_reader._maybe_trigger_autocompact(
                state=state_compact_turn, session_id="conv-1", cascade_id="c1"
            )
            is False
        )

        # 3. Errored planner turn never triggers auto-compact.
        state_err = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=200_000,
            on_autocompact=_on_autocompact,
        )
        for step in (
            _user_step("run", step_idx=0, execution_id="u2"),
            _planner_step(step_idx=1, input_tokens=250_000, with_tool_call=True),
            _planner_step(
                step_idx=2,
                input_tokens=0,
                status="CORTEX_STEP_STATUS_ERROR",
            ),
        ):
            await agy_reader._process_committed_step(
                step,
                client=client,
                session_id="conv-1",
                cascade_id="c1",
                state=state_err,
                on_pending_interaction=_noop_interaction,
            )
        assert (
            await agy_reader._maybe_trigger_autocompact(
                state=state_err, session_id="conv-1", cascade_id="c1"
            )
            is False
        )

        # 4. Snapshot replay where old turn exceeded cap but latest turn is below cap -> no fire.
        state_replay = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=200_000,
            on_autocompact=_on_autocompact,
        )
        for step in (
            _user_step("old big turn", step_idx=0, execution_id="r0"),
            _planner_step(step_idx=1, input_tokens=300_000),
            _user_step("recent small turn", step_idx=2, execution_id="r2"),
            _planner_step(step_idx=3, input_tokens=40_000),
        ):
            await agy_reader._process_committed_step(
                step,
                client=client,
                session_id="conv-1",
                cascade_id="c1",
                state=state_replay,
                on_pending_interaction=_noop_interaction,
            )
        assert (
            await agy_reader._maybe_trigger_autocompact(
                state=state_replay, session_id="conv-1", cascade_id="c1"
            )
            is False
        )

    assert calls == []


@pytest.mark.asyncio
async def test_reader_autocompact_survives_callback_error_and_handles_stream_and_stranded_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def _failing_compact() -> bool:
        calls.append("fail")
        raise RuntimeError("tmux temporarily unavailable")

    async with _make_mock_client() as client:
        # Callback error is caught and logged, never crashing the reader.
        state_fail = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=100_000,
            on_autocompact=_failing_compact,
        )
        for step in (
            _user_step("turn", step_idx=0, execution_id="f0"),
            _planner_step(step_idx=1, input_tokens=150_000),
        ):
            await agy_reader._process_committed_step(
                step,
                client=client,
                session_id="conv-1",
                cascade_id="c1",
                state=state_fail,
                on_pending_interaction=_noop_interaction,
            )
        assert (
            await agy_reader._maybe_trigger_autocompact(
                state=state_fail, session_id="conv-1", cascade_id="c1"
            )
            is False
        )
        assert calls == ["fail"]
        assert state_fail.autocompact_in_flight is False

        # Pending interaction blocks auto-compact even if turn looks closed.
        blocker = asyncio.create_task(asyncio.sleep(10))
        try:
            state_waiting = agy_reader._ReaderState(
                seen=set(),
                interacted=set(),
                autocompact_tokens=100_000,
                on_autocompact=_failing_compact,
                interaction_task=blocker,
                turn_active=False,
                turn_closed_for_autocompact=True,
                last_context_tokens=150_000,
            )
            assert (
                await agy_reader._maybe_trigger_autocompact(
                    state=state_waiting, session_id="conv-1", cascade_id="c1"
                )
                is False
            )
        finally:
            blocker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocker

        # Stranded-turn idle backstop also triggers auto-compact cleanly.
        stranded_calls: list[int] = []

        async def _ok_compact() -> bool:
            stranded_calls.append(1)
            return True

        state_stranded = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=100_000,
            on_autocompact=_ok_compact,
            turn_active=True,
            last_context_tokens=160_000,
            last_user_input_text="long task",
        )
        await agy_reader._close_stranded_turn(
            client=client,
            session_id="conv-1",
            cascade_id="c1",
            state=state_stranded,
        )
        assert stranded_calls == [1]

        # Stream loop triggers auto-compact once a frame finishes a turn over threshold.
        stream_calls: list[int] = []

        async def _stream_compact() -> bool:
            stream_calls.append(1)
            return True

        frame_sent = [False]

        async def _fake_stream(_port: int, _cascade_id: str):
            frame_sent[0] = True
            yield {
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "steps": [
                            _user_step("stream turn", step_idx=0, execution_id="s0"),
                            _planner_step(
                                step_idx=1, input_tokens=50_000, cache_read_tokens=80_000
                            ),
                        ]
                    }
                }
            }

        async def _no_sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(agy_reader, "stream_agent_state_updates", _fake_stream)
        monkeypatch.setattr(agy_reader, "_sleep", _no_sleep)
        state_stream = agy_reader._ReaderState(
            seen=set(),
            interacted=set(),
            autocompact_tokens=120_000,
            on_autocompact=_stream_compact,
        )
        await agy_reader._stream_loop(
            port=12345,
            cascade_id="c1",
            client=client,
            session_id="conv-1",
            on_pending_interaction=_noop_interaction,
            state=state_stream,
            stop=lambda: frame_sent[0],
        )
        assert stream_calls == [1]
