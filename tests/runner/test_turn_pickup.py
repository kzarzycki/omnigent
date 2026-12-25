"""A turn whose shared worker dies goes on in a new one, and shows nothing twice."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest

from omnigent.inner.executor import SHARED_AGENT_LOST_CODE
from omnigent.runner.turn_pickup import ReceivedTurn, TurnPickups, TurnStream

_DEAD = httpx.ReadError("the worker is gone")


# ---- what a replay adds ----


def _envelope(response_id: str) -> list[dict]:
    response = {"id": response_id, "model": "agent"}
    kinds = ("response.created", "response.in_progress")
    return [{"type": kind, "response": response} for kind in kinds]


def _text(delta: str) -> dict:
    return {"type": "response.output_text.delta", "delta": delta}


def _thought(delta: str) -> dict:
    return {"type": "response.reasoning_text.delta", "delta": delta}


def _call(call_id: str, status: str = "completed", agent: str = "agent") -> dict:
    item = {"type": "function_call", "call_id": call_id, "status": status, "agent": agent}
    return {"type": "response.output_item.done", "item": item}


def _output(call_id: str) -> dict:
    item = {"type": "function_call_output", "call_id": call_id, "status": "completed"}
    return {"type": "response.output_item.done", "item": item}


def _usage(**usage: float) -> dict:
    return {"type": "response.usage.delta", "usage": usage}


def _end(response_id: str, kind: str = "completed", **response: Any) -> dict:
    body = {"id": response_id, "status": kind, **response}
    return {"type": f"response.{kind}", "response": body}


def _replayed(first: list[dict], again: list[dict]) -> list[dict]:
    """What the conversation gets of *again* after it got *first*."""
    turn = ReceivedTurn()
    for event in [*_envelope("resp_1"), *first]:
        assert turn.take(event) == [event]
    turn.start_replay()
    return [shown for event in [*_envelope("resp_2"), *again] for shown in turn.take(event)]


@pytest.mark.parametrize(
    ("first", "again", "shown"),
    [
        (["one ", "two "], ["one ", "two ", "three"], ["three"]),
        (["one tw"], ["one ", "two ", "three"], ["o ", "three"]),
        (["one ", "two"], ["one two three"], [" three"]),
        (["one ", "two "], ["one "], []),
        ([], ["one"], ["one"]),
        (["one ", "two "], ["one ", "zwei ", "drei"], ["one ", "zwei ", "drei"]),
        (["marker", "one"], ["one", "two"], ["one", "two"]),
    ],
)
def test_text_is_shown_from_where_the_first_stream_broke_or_whole_if_it_differs(
    first: list[str], again: list[str], shown: list[str]
) -> None:
    events = _replayed([_text(part) for part in first], [_text(part) for part in again])
    assert [event["delta"] for event in events] == shown


def test_text_with_a_message_id_is_left_to_its_own_deduplication() -> None:
    tagged = {**_text("one"), "message_id": "msg_1"}
    assert _replayed([tagged], [tagged, _text("one")]) == [tagged, _text("one")]


def test_calls_are_shown_once_and_a_call_to_make_is_never_dropped() -> None:
    first = [_call("a", "in_progress"), _call("b"), _output("b"), _call("c", "action_required")]
    again = [
        _call("a", "in_progress"),
        _call("a"),
        _output("a"),
        _call("b", "in_progress"),  # finished before: it must not look open again
        _call("b"),
        _output("b"),
        _call("c", "action_required"),
        *[
            {"type": "response.output_item.done", "item": {"type": "message", "n": n}}
            for n in "12"
        ],
    ]
    assert _replayed(first, again) == [_call("a"), _output("a"), *again[-3:]]


def test_helpers_are_reported_once() -> None:
    def helper(kind: str, **more: str) -> dict:
        return {"type": f"subagent.{kind}", "child_key": "h1", **more}

    first = [helper("started"), helper("tool_call", call_id="x")]
    again = [*first, helper("tool_call", call_id="y"), helper("completed", ok="yes")]
    assert _replayed(first, again) == again[2:]


def test_each_thought_is_shown_as_often_as_the_agent_had_it() -> None:
    first = [_thought("hm"), _thought("so")]
    again = [_thought("back again"), _thought("hm"), _thought("so"), _thought("hm")]
    assert _replayed(first, again) == [_thought("back again"), _thought("hm")]


def test_usage_is_counted_once_and_gauges_pass() -> None:
    first = [_usage(input_tokens=100, cost_usd=0.5), _usage(input_tokens=50, output_tokens=5)]
    again = [
        _usage(input_tokens=100, cost_usd=0.5),
        _usage(input_tokens=80, output_tokens=5, context_tokens=9),
        _end("resp_2", usage={"input_tokens": 10, "cost_usd": 0.25, "model": "m"}),
    ]
    later, end = _replayed(first, again)
    assert later["usage"] == {"input_tokens": 30, "output_tokens": 0, "context_tokens": 9}
    assert end["response"]["usage"] == {"input_tokens": 10, "cost_usd": 0.25, "model": "m"}


def test_usage_the_new_worker_reports_only_at_the_end_is_counted_once() -> None:
    end = _end("resp_2", usage={"input_tokens": 150, "output_tokens": 7})
    (shown,) = _replayed([_usage(input_tokens=100, output_tokens=7)], [end])
    assert shown["response"]["usage"] == {"input_tokens": 50, "output_tokens": 0}


def test_a_replay_goes_on_under_the_id_the_turn_started_with() -> None:
    call, end = _replayed([], [_call("a", agent="resp_2"), _end("resp_2")])
    assert call["item"]["agent"] == "resp_1"
    assert end["response"]["id"] == "resp_1"


def test_an_envelope_the_conversation_never_got_is_passed_under_the_first_id() -> None:
    turn = ReceivedTurn()
    created, _ = _envelope("resp_1")
    assert turn.take(created) == [created]
    turn.start_replay()
    again_created, in_progress = _envelope("resp_2")
    assert turn.take(again_created) == []
    (shown,) = turn.take(in_progress)
    assert shown["response"]["id"] == "resp_1"


def test_only_cards_nobody_answered_are_closed_for_a_replay() -> None:
    turn = ReceivedTurn()
    for card in ("answered", "open"):
        turn.take({"type": "response.elicitation_request", "elicitation_id": card})
    turn.take({"type": "response.elicitation_resolved", "elicitation_id": "answered"})
    closed = turn.start_replay()
    assert [(e["type"], e["elicitation_id"]) for e in closed] == [
        ("response.elicitation_resolved", "open")
    ]
    assert turn.start_replay() == []


# ---- the stream across workers ----


class _Worker:
    """A worker's client: it answers each turn with the next script, then breaks or ends."""

    is_closed = False

    def __init__(self, *scripts: list[dict | Exception | asyncio.Event], status: int = 200):
        self.scripts = list(scripts)
        self.status = status
        self.turns: list[dict] = []
        self.posts: list[dict] = []
        self.refuses = False
        self.dead = False

    @asynccontextmanager
    async def stream(self, _method: str, _url: str, *, json: dict, timeout: object):
        assert timeout is None
        if self.refuses:
            raise httpx.ConnectError("refused")
        self.turns.append({**json, "content": list(json["content"])})
        yield _Response(self.scripts.pop(0) if self.scripts else [], self.status)

    async def post(self, _url: str, *, json: dict, timeout: float) -> httpx.Response:
        assert timeout
        self.posts.append(json)
        return httpx.Response(204)


class _Response:
    def __init__(self, script: list, status: int) -> None:
        self.script, self.status_code = script, status

    async def aiter_text(self) -> AsyncIterator[str]:
        for step in self.script:
            if isinstance(step, Exception):
                raise step
            if isinstance(step, asyncio.Event):
                await step.wait()
                continue
            frame = f"event: {step['type']}\ndata: {json.dumps(step)}\n\n"
            for half in (frame[:9], frame[9:]):  # frames may come in pieces
                yield half


class _Manager:
    """The process manager's part: a dead worker is replaced by the next one."""

    def __init__(self, *workers: _Worker, shared: bool = True) -> None:
        self.workers, self.shared = list(workers), shared
        self.current = self.workers.pop(0)
        self.in_flight: list[str] = []
        self.dies = True
        self.on_lookup: Callable[[], None] = lambda: None

    def on_shared_worker(self, _conversation: str) -> bool:
        return self.shared

    def registered_client(self, _conversation: str) -> _Worker:
        return self.current

    async def shared_worker_died(self, _conversation: str, client: _Worker) -> bool:
        if self.dies and client is self.current:
            client.dead = True
        return self.dies

    async def get_client(self, _conversation: str, _harness: str, env: object = None) -> _Worker:
        assert env == {"A": "1"}
        await asyncio.sleep(0)
        if self.current.dead:
            if not self.workers:
                raise RuntimeError("no worker stayed up")
            self.current = self.workers.pop(0)
        self.on_lookup()
        return self.current

    def mark_in_flight(self, _conversation: str, response_id: str) -> None:
        self.in_flight.append(response_id)


class _Turn:
    """One turn of conversation "c", read as the runner reads it."""

    def __init__(self, manager: _Manager) -> None:
        self.manager = manager
        self.pickups = TurnPickups(manager)  # type: ignore[arg-type]
        self.owned, self.interrupted, self.lost = True, False, 0
        self.history = [{"id": "item_1"}]
        self.events: list[dict] = []
        self.stream: TurnStream | None = None

    def _on_lost(self) -> None:
        self.lost += 1

    async def run(self) -> list[dict]:
        async with self.pickups.stream(
            "c",
            "acp",
            self.manager.current,  # type: ignore[arg-type]
            "/events",
            json={"content": self.history},
            env={"A": "1"},
            owned=lambda: self.owned,
            interrupted=lambda: self.interrupted,
            on_lost=self._on_lost,
        ) as self.stream:
            assert self.stream.status_code == 200
            async for text in self.stream.aiter_text():
                if "data: " in text:
                    self.events.append(json.loads(text.partition("data: ")[2]))
        return self.events

    @property
    def text(self) -> str:
        return "".join(e.get("delta", "") for e in self.events)


def _allowed(allowed: bool = True, **more: bool) -> dict:
    return {"type": "prompt.resendable", "allowed": allowed, **more}


def _start(response_id: str, *events: dict, allowed: bool = True) -> list[dict]:
    return [*_envelope(response_id), _allowed(allowed), *events]


async def test_a_turn_goes_on_in_a_new_worker_with_the_prompt_it_was_sent() -> None:
    first = _Worker([*_start("resp_1", _text("one ")), _DEAD])
    second = _Worker(_start("resp_2", _text("one "), _text("two"), _end("resp_2")))
    turn = _Turn(manager := _Manager(first, second))
    turn.history.append({"id": "item_2"})
    lost_at: list[int] = []
    manager.on_lookup = lambda: lost_at.append(turn.lost)

    task = asyncio.create_task(turn.run())
    await asyncio.sleep(0)
    turn.history.append({"type": "function_call"})  # the live history grows with the turn
    await task

    assert turn.text == "one two"
    assert [e["type"] for e in turn.events].count("response.created") == 1
    assert turn.events[-1]["response"]["id"] == "resp_1"
    assert first.turns == second.turns == [{"content": [{"id": "item_1"}, {"id": "item_2"}]}]
    assert manager.in_flight == ["resp_1"]  # or the idle reaper would take the new worker
    assert turn.lost == 1 and lost_at[0] == 1  # dropped before anything new could fail
    assert turn.stream.client is second


@pytest.mark.parametrize(
    ("change", "allowed"),
    [
        ("agent does not know prompts", False),
        ("own worker", True),
        ("not dead", True),
        ("superseded", True),
        ("already over", True),
        ("no word on it", None),
    ],
)
async def test_a_turn_that_may_not_be_picked_up_breaks_as_before(
    change: str, allowed: bool | None
) -> None:
    events = _start("resp_1", _text("one "), allowed=bool(allowed))
    if allowed is None:
        events = [e for e in events if e["type"] != "prompt.resendable"]
    if change == "already over":
        events.append(_end("resp_1"))
    second = _Worker()
    turn = _Turn(manager := _Manager(_Worker([*events, _DEAD]), second))
    manager.shared = change != "own worker"
    manager.dies = change != "not dead"
    turn.owned = change != "superseded"

    with pytest.raises(httpx.ReadError):
        await turn.run()

    assert second.turns == [] and turn.lost == 0
    assert "one " in turn.text


async def test_a_second_death_breaks_the_stream() -> None:
    first, second = (_Worker([*_start(r), _DEAD]) for r in ("resp_1", "resp_2"))
    third = _Worker()
    turn = _Turn(_Manager(first, second, third))
    with pytest.raises(httpx.ReadError):
        await turn.run()
    assert third.turns == []


async def test_a_new_worker_that_cannot_start_or_refuses_ends_the_turn_with_its_cause() -> None:
    turn = _Turn(_Manager(_Worker([*_start("resp_1"), _DEAD])))
    with pytest.raises(RuntimeError, match="no worker stayed up"):
        await turn.run()
    turn = _Turn(_Manager(_Worker([*_start("resp_1"), _DEAD]), _Worker(status=503)))
    with pytest.raises(RuntimeError, match="HTTP 503"):
        await turn.run()


def _agent_lost(response_id: str) -> dict:
    return _end(response_id, "failed", error={"code": SHARED_AGENT_LOST_CODE, "message": "gone"})


async def test_a_dead_agent_is_picked_up_in_the_same_worker_and_a_second_one_reported() -> None:
    worker = _Worker(
        _start("resp_1", _text("one "), _agent_lost("resp_1")),
        _start("resp_2", _text("one "), _text("two"), _agent_lost("resp_2")),
    )
    turn = _Turn(_Manager(worker))
    await turn.run()
    assert turn.text == "one two" and len(worker.turns) == 2
    assert [e["type"] for e in turn.events].count("response.failed") == 1
    assert turn.events[-1]["response"]["error"]["message"] == "gone"
    assert turn.events[-1]["response"]["id"] == "resp_1"


async def test_another_failure_is_not_retried() -> None:
    failed = _end("resp_1", "failed", error={"code": "other", "message": "no"})
    worker = _Worker(_start("resp_1", failed))
    turn = _Turn(_Manager(worker))
    await turn.run()
    assert turn.events[-1] == failed and len(worker.turns) == 1


async def test_a_card_open_at_the_death_is_closed_before_the_replay() -> None:
    card = {"type": "response.elicitation_request", "elicitation_id": "old"}
    first = _Worker([*_start("resp_1", card), _DEAD])
    second = _Worker(_start("resp_2", {**card, "elicitation_id": "new"}, _end("resp_2")))
    turn = _Turn(_Manager(first, second))
    await turn.run()
    cards = [(e["type"], e["elicitation_id"]) for e in turn.events if "elicitation_id" in e]
    assert cards == [
        ("response.elicitation_request", "old"),
        ("response.elicitation_resolved", "old"),
        ("response.elicitation_request", "new"),
    ]


async def test_a_worker_found_dead_when_the_turn_is_sent_is_replaced() -> None:
    gone, second = _Worker(), _Worker(_start("resp_1", _end("resp_1")))
    gone.refuses = True
    turn = _Turn(_Manager(gone, second))
    await turn.run()
    assert len(second.turns) == 1 and turn.stream.client is second


async def test_a_worker_replaced_on_the_way_is_the_one_the_turn_talks_to() -> None:
    leaving, second = _Worker(), _Worker(_start("resp_1", _end("resp_1")))
    leaving.refuses = leaving.dead = True
    turn = _Turn(manager := _Manager(leaving, second))
    manager.worker_left = lambda *_: True  # type: ignore[attr-defined]
    await turn.run()
    assert len(second.turns) == 1 and turn.stream.client is second


@pytest.mark.parametrize("change", ["own worker", "not dead"])
async def test_a_refused_connection_is_otherwise_an_error(change: str) -> None:
    gone, second = _Worker(), _Worker()
    gone.refuses = True
    turn = _Turn(manager := _Manager(gone, second))
    manager.shared, manager.dies = change != "own worker", change != "not dead"
    with pytest.raises(httpx.ConnectError):
        await turn.run()
    assert second.turns == []


async def test_results_for_a_worker_the_turn_left_fail_nothing() -> None:
    broken, resumed = asyncio.Event(), asyncio.Event()
    first = _Worker([*_start("resp_1", _text("one")), broken, _DEAD])
    second = _Worker([*_start("resp_2", _text("one"), _text("two")), resumed, _end("resp_2")])
    turn = _Turn(manager := _Manager(first, second))
    task = asyncio.create_task(turn.run())
    while turn.text != "one":
        await asyncio.sleep(0)
    manager.dies = False
    assert not await turn.stream.moves_from(first)  # it only failed to deliver
    manager.dies = True
    assert await turn.stream.moves_from(first)  # seen before the stream breaks
    seen_on_the_way: list[Any] = []
    manager.on_lookup = lambda: seen_on_the_way.append(
        asyncio.ensure_future(turn.stream.moves_from(first))
    )
    broken.set()
    while turn.text != "onetwo":
        await asyncio.sleep(0)
    assert all(await asyncio.gather(*seen_on_the_way)) and seen_on_the_way
    assert await turn.stream.moves_from(first)
    assert not await turn.stream.moves_from(second)  # its next death is final
    resumed.set()
    await task


# ---- a stop around the death ----


async def _stopped(turn: _Turn) -> None:
    while turn.pickups._stops:
        await asyncio.sleep(0)


async def test_a_turn_stopped_before_its_worker_died_ends_cancelled_and_stops_the_agent() -> None:
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    second = _Worker(_start("resp_2", _text("one"), _text("two"), _end("resp_2", "cancelled")))
    turn = _Turn(_Manager(first, second))
    turn.interrupted = True
    await turn.run()
    assert turn.events[-1]["type"] == "response.cancelled"
    assert turn.events[-1]["response"]["status"] == "cancelled"
    assert turn.events[-1]["response"]["id"] == "resp_1"
    assert turn.text == "one"
    await _stopped(turn)
    assert second.turns == first.turns and second.posts == [{"type": "interrupt"}]


async def test_the_agent_is_stopped_once_it_has_the_turn() -> None:
    has_it = asyncio.Event()
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    second = _Worker([*_start("resp_2"), has_it, _text("one"), _end("resp_2", "cancelled")])
    turn = _Turn(_Manager(first, second))
    turn.interrupted = True
    await turn.run()
    for _ in range(20):
        await asyncio.sleep(0)
    assert second.turns and second.posts == []  # it would have reached nobody
    has_it.set()
    await _stopped(turn)
    assert second.posts == [{"type": "interrupt"}]


async def test_a_turn_stopped_while_the_new_worker_starts_is_not_shown_again() -> None:
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    second = _Worker(_start("resp_2", _text("one"), _end("resp_2", "cancelled")))
    turn = _Turn(manager := _Manager(first, second))

    def stop() -> None:
        turn.interrupted = True

    manager.on_lookup = stop
    await turn.run()
    assert turn.events[-1]["type"] == "response.cancelled"
    await _stopped(turn)
    assert len(second.turns) == 1 and second.posts == [{"type": "interrupt"}]


@pytest.mark.parametrize("person", [True, False])
async def test_a_turn_cut_off_before_the_agent_has_it_stops_the_agent_for_a_person_only(
    person: bool,
) -> None:
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    replay = _start("resp_2", _text("one"), _end("resp_2", "cancelled"))
    second = _Worker([*_envelope("resp_2"), asyncio.Event()], replay)
    turn = _Turn(_Manager(first, second))
    task = asyncio.create_task(turn.run())
    while not second.turns:
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)
    turn.interrupted = person
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _stopped(turn)
    assert len(second.turns) == (2 if person else 1)
    assert second.posts == ([{"type": "interrupt"}] if person else [])


@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_cancel_the_agent_took_is_not_sent_again(confirmed: bool) -> None:
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    seen = [_text("one")] if confirmed else []
    replay = _start("resp_3", _text("one"), _end("resp_3", "cancelled"))
    told = asyncio.Event()
    second = _Worker([*_start("resp_2", *seen), told, _end("resp_2", "cancelled")], replay)
    turn = _Turn(_Manager(first, second))
    task = asyncio.create_task(turn.run())
    while not second.turns:
        await asyncio.sleep(0)
    turn.interrupted = True
    told.set()
    await task
    await _stopped(turn)
    assert len(second.turns) == (1 if confirmed else 2)


async def test_a_cancel_a_dead_agent_could_not_pass_on_reaches_the_next_one() -> None:
    lost = [_allowed(cancel_lost=True), _end("resp_1", "cancelled")]
    replay = _start("resp_2", _text("one"), _end("resp_2", "cancelled"))
    worker = _Worker(_start("resp_1", _text("one"), *lost), replay)
    turn = _Turn(_Manager(worker))
    turn.interrupted = True
    await turn.run()
    await _stopped(turn)
    assert len(worker.turns) == 2 and worker.posts == [{"type": "interrupt"}]


async def test_the_next_turn_waits_until_the_agent_was_stopped() -> None:
    stopping = asyncio.Event()
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    second = _Worker(
        [*_start("resp_2", _text("one")), stopping, _end("resp_2", "cancelled")],
        _start("resp_3", _end("resp_3")),
    )
    turn = _Turn(_Manager(first, second))
    turn.interrupted = True
    await turn.run()
    turn.interrupted = False
    while not second.turns:
        await asyncio.sleep(0)
    following = asyncio.create_task(turn.run())
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(second.turns) == 1
    stopping.set()
    await following
    assert len(second.turns) == 2 and turn.events[-1]["response"]["id"] == "resp_3"


async def test_an_agent_that_cannot_be_reached_to_stop_blocks_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    turn = _Turn(_Manager(_Worker([*_start("resp_1", _text("one")), _DEAD])))
    turn.interrupted = True
    await turn.run()
    await _stopped(turn)
    assert turn.events[-1]["type"] == "response.cancelled"
    assert "could not stop the agent's side" in caplog.text
