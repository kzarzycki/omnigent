"""What tells the death of a shared worker, or of the agent in it, from any other end."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.inner.executor import (
    SHARED_AGENT_LOST_CODE,
    Executor,
    ExecutorError,
    PromptResendable,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
)
from omnigent.runtime.harnesses import _shared_worker_pool as worker_pool
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.runtime.harnesses._shared_worker_pool import SharedWorkerPool
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.schemas import CreateResponseRequest
from tests.runtime.harnesses.test_shared_worker import (  # noqa: F401 — two are fixtures
    FakeWorker,
    _attach,
    pool,
    workers,
)

pytestmark = pytest.mark.asyncio


async def test_every_conversation_sees_the_worker_die(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
) -> None:
    handles = [await _attach(pool, name) for name in "ab"]
    seen = [asyncio.create_task(handle.worker_died()) for handle in handles]
    await asyncio.sleep(0)
    assert not any(task.done() for task in seen)  # the stream breaks before the exit is known
    workers[0].process.exits(-9)
    assert await asyncio.gather(*seen) == [True, True]
    assert await handles[0].worker_died()


async def test_a_worker_that_lives_on_did_not_die(
    pool: SharedWorkerPool,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_pool, "_DEATH_SEEN_WITHIN_S", 0.01)
    assert not await (await _attach(pool, "a")).worker_died()


async def test_a_worker_that_left_idle_did_not_die(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
) -> None:
    handle = await _attach(pool, "a")
    workers[0].ending_file.touch()
    workers[0].process.exits(0)
    assert not await handle.worker_died()


@pytest.mark.parametrize("end", ["terminate", "kill"])
@pytest.mark.parametrize("before", [True, False])
async def test_a_conversation_that_was_let_go_saw_no_death(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
    end: str,
    before: bool,
) -> None:
    handle = await _attach(pool, "a")
    if before:
        getattr(handle, end)()
    seen = asyncio.create_task(handle.worker_died())
    await asyncio.sleep(0)
    if not before:
        getattr(handle, end)()
    workers[0].process.exits(-15)
    assert not await seen


async def test_a_worker_ended_for_a_stuck_release_died_for_the_others(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
) -> None:
    stuck, other = [await _attach(pool, name) for name in "ab"]
    workers[0].unreachable.add("DELETE")
    stuck.terminate()
    await stuck.wait()
    assert workers[0].process.stopped == ["terminate_tree"]
    workers[0].process.exits(-15)
    assert await other.worker_died()


async def test_the_manager_reports_a_death_to_the_client_it_happened_to(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
    tmp_path: Path,
) -> None:
    manager = HarnessProcessManager(tmp_parent=tmp_path)
    handle, client, other = await _attach(pool, "a"), object(), object()
    entry: Any = SimpleNamespace(process=handle, client=client)
    manager._entries["a"] = entry
    manager._entries["own"] = SimpleNamespace(process=workers[0].process, client=client)
    workers[0].process.exits(-9)

    assert manager.on_shared_worker("a") and not manager.on_shared_worker("own")
    assert not manager.on_shared_worker("nobody")
    died: Any = manager.shared_worker_died
    assert await died("a", client)
    assert not await died("a", other)  # it was replaced
    assert not await died("own", client) and not await died("nobody", client)
    manager._shutting_down = True
    assert not await died("a", client)
    manager._shutting_down = False
    del manager._entries["a"]
    assert not await died("a", client)


async def test_a_release_during_the_wait_for_the_exit_is_no_death(
    pool: SharedWorkerPool,  # noqa: F811
    workers: list[FakeWorker],  # noqa: F811
    tmp_path: Path,
) -> None:
    manager = HarnessProcessManager(tmp_parent=tmp_path)
    client: Any = object()
    entry: Any = SimpleNamespace(process=await _attach(pool, "a"), client=client)
    manager._entries["a"] = entry
    seen = asyncio.create_task(manager.shared_worker_died("a", client))
    await asyncio.sleep(0)
    del manager._entries["a"]
    workers[0].process.exits(-9)
    assert not await seen


# ---- the adapter ----


def _context() -> TurnContext:
    return TurnContext("resp_1", asyncio.Queue(), asyncio.Event(), session_id="conv")


def _emitted(ctx: TurnContext) -> list[dict]:
    events = [ctx._event_queue.get_nowait() for _ in range(ctx._event_queue.qsize())]
    return [json.loads(event.model_dump_json(exclude_none=True)) for event in events if event]


class _Script(Executor):
    def __init__(self, *events: object) -> None:
        self.events = events
        self.on_event = lambda: None

    async def run_turn(self, *_: object, **__: object) -> AsyncIterator[Any]:
        for event in self.events:
            self.on_event()
            yield event


async def test_the_resend_permission_reaches_the_runner_and_is_no_progress() -> None:
    adapter, ctx = ExecutorAdapter(executor_factory=_Script), _context()
    adapter._translate_event(PromptResendable(allowed=False), ctx)
    (event,) = _emitted(ctx)
    assert (event["type"], event["allowed"]) == ("prompt.resendable", False)
    assert not ctx._has_progress  # the scaffold may still retry a wedged start
    adapter._translate_event(TextChunk(text="hi"), ctx)
    assert ctx._has_progress


@pytest.mark.parametrize(
    ("last", "reported"),
    [
        (ExecutorError(message="gone", code=SHARED_AGENT_LOST_CODE), True),
        (ExecutorError(message="gone"), False),
        (TextChunk(text="late"), False),
    ],
)
async def test_a_cancel_that_met_a_dead_agent_is_reported_undelivered(
    last: object, reported: bool
) -> None:
    executor = _Script(last)
    adapter, ctx = ExecutorAdapter(executor_factory=lambda: executor), _context()
    executor.on_event = ctx.cancelled.set
    await adapter.run_turn(CreateResponseRequest(model="agent", input="hi"), ctx)
    lost = [event for event in _emitted(ctx) if event["type"] == "prompt.resendable"]
    assert [event["cancel_lost"] for event in lost] == ([True] if reported else [])


async def test_a_call_that_finished_undispatched_leaves_its_id_to_no_later_call() -> None:
    """In a replayed turn the earlier calls are only observed, and a new one is dispatched."""
    adapter, ctx = ExecutorAdapter(executor_factory=_Script), _context()
    adapter._current_ctx, adapter._current_agent = ctx, "agent"

    def call(name: str) -> ToolCallRequest:
        return ToolCallRequest(name="whoami", args={}, metadata={"call_id": name})

    adapter._translate_event(call("replayed"), ctx)
    done = ToolCallComplete(
        name="whoami",
        status=ToolCallStatus.SUCCESS,
        result="me",
        metadata={"call_id": "replayed"},
    )
    adapter._translate_event(done, ctx)
    adapter._translate_event(call("live"), ctx)
    _emitted(ctx)

    running = asyncio.create_task(adapter._stable_tool_executor("whoami", {}))
    await asyncio.sleep(0)
    (event,) = _emitted(ctx)
    assert event["item"]["call_id"] == "live"
    ctx._complete_tool("live", "me")
    await running
