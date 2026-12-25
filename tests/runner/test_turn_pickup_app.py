"""The runner app around a turn that moves to a new worker: its tools, status, history and stop."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner import app as runner_app
from omnigent.runner import create_runner_app, tool_dispatch
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.runner.conftest import NullServerClient, _runner_client
from tests.runner.test_turn_pickup import (
    _DEAD,
    _call,
    _end,
    _Manager,
    _start,
    _text,
    _Worker,
)

_SESSION = "conv_pickup"
_EVENTS = f"/v1/sessions/{_SESSION}/events"


class _AppManager(_Manager):
    """The rest of what the app asks of a process manager."""

    handles_tool_dispatch = True

    async def get_client(self, conversation: str, harness: str, env: object = None) -> _Worker:
        del env
        return await super().get_client(conversation, harness, {"A": "1"})

    def has_session(self, _conversation: str) -> bool:
        return True

    def has_active_turn(self, _conversation: str) -> bool:
        return False

    def clear_in_flight(self, _conversation: str) -> None: ...

    def note_activity(self, _conversation: str) -> None: ...

    async def release(self, _conversation: str, **_: object) -> None: ...


class _Session:
    """A session of a runner app over scripted workers, and all that was published for it."""

    def __init__(self, client: httpx.AsyncClient, app: Any) -> None:
        self.client, self.app = client, app
        self.published: list[dict] = []

    async def send(self, text: str) -> None:
        content = [{"type": "input_text", "text": text}]
        body = {"type": "message", "role": "user", "agent_id": "agent", "content": content}
        response = await self.client.post(_EVENTS, json={**body, "persisted_item_id": text})
        assert response.status_code == 202, response.text

    async def until(self, done: Callable[[], object]) -> None:
        async with asyncio.timeout(5):
            while not done():
                queue = self.app.state.session_event_queues.get(_SESSION)
                while queue is not None and not queue.empty():
                    self.published.append(queue.get_nowait())
                await asyncio.sleep(0.005)

    async def over(self) -> str:
        await self.until(lambda: self.statuses[-1:] and self.statuses[-1] != "running")
        return self.statuses[-1]

    @property
    def statuses(self) -> list[str]:
        return [e["status"] for e in self.published if e.get("type") == "session.status"]

    @property
    def text(self) -> str:
        """The text the server stores: what each closed segment holds."""
        items = [e["item"] for e in self.published if e.get("text_segment")]
        return "".join(part["text"] for item in items for part in item["content"])


@pytest.fixture
async def session_of(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> AsyncIterator[Callable[[_AppManager], Any]]:
    # Rendering an expected failure's rich traceback can take longer than the tests wait.
    monkeypatch.setattr(logging.getLogger("omnigent.runner.app"), "handlers", [caplog.handler])
    monkeypatch.setattr(logging.getLogger("omnigent.runner.app"), "propagate", False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    agents = [{"name": "Gemini", "command": "gemini"}]
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"acp": {"agents": agents}}))
    clients: list[Any] = []

    async def build(manager: _AppManager) -> _Session:
        config = {"harness": "acp:gemini"}
        spec = AgentSpec(
            spec_version=1, name="a", executor=ExecutorSpec(type="omnigent", config=config)
        )

        async def resolve(_agent: str, _session: str | None = None) -> AgentSpec:
            return spec

        app = create_runner_app(
            process_manager=manager,  # type: ignore[arg-type]
            spec_resolver=resolve,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        app.state.session_event_queues.clear()  # shared by the apps of one process
        clients.append(_runner_client(app))
        return _Session(await clients[-1].__aenter__(), app)

    yield build
    for client in clients:
        await client.__aexit__(None, None, None)


def _make_call(call_id: str) -> dict:
    event = _call(call_id, "action_required")
    event["item"].update(name="sys_session_list", arguments="{}", id=f"fc_{call_id}")
    return event


async def test_a_picked_up_turn_is_one_turn_to_the_session(session_of: Any) -> None:
    done = {**_call("t")["item"], "name": "Bash", "arguments": "{}"}
    call = {"type": "response.output_item.done", "item": done}
    first = _Worker([*_start("resp_1", _text("one "), call, _text("two ")), _DEAD])
    replay = [_text("one "), call, _text("two "), _text("three"), _end("resp_2")]
    second = _Worker(_start("resp_2", *replay), _start("resp_3", _end("resp_3")))
    session = await session_of(_AppManager(first, second))

    await session.send("go")
    assert await session.over() == "idle"

    assert session.statuses == ["running", "idle"]
    assert session.text == "one two three"
    kinds = [e["type"] for e in session.published]
    assert "response.failed" not in kinds and kinds.count("response.completed") == 1
    # The next turn's history has it once too.
    await session.send("next")
    await session.until(lambda: len(second.turns) == 2)
    history = second.turns[1]["content"]
    said = [item for item in history if item.get("role") == "assistant"]
    assert [part["text"] for item in said for part in item["content"]] == ["one two three"]
    assert [i.get("call_id") for i in history if i["type"] == "function_call"] == ["t"]


@pytest.mark.parametrize("ends", ["runs on", "fails as the worker dies"])
async def test_a_tool_call_of_the_dead_worker_is_dropped_and_new_ones_go_to_the_new(
    session_of: Any, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    calls: list[tuple[str, object]] = []
    dropped: list[str] = []
    dying = asyncio.Event()

    async def dispatch(*, call_id: str, harness_client: object, **_: object) -> None:
        calls.append((call_id, harness_client))
        if call_id == "old":
            try:
                if ends == "runs on":
                    dying.set()
                    await asyncio.Event().wait()
                raise httpx.ConnectError("its worker is gone")
            except asyncio.CancelledError:
                dropped.append(call_id)
                raise
            finally:
                dying.set()

    monkeypatch.setattr(tool_dispatch, "dispatch_tool_locally", dispatch)
    first = _Worker([*_start("resp_1", _make_call("old")), dying, _DEAD])
    second = _Worker(_start("resp_2", _make_call("new"), _text("on"), _end("resp_2")))
    session = await session_of(_AppManager(first, second))

    await session.send("go")
    assert await session.over() == "idle", session.published

    assert calls == [("old", first), ("new", second)]
    assert dropped == (["old"] if ends == "runs on" else [])
    assert session.text == "on" and session.statuses == ["running", "idle"]


async def test_a_tool_result_a_living_worker_did_not_take_still_recovers_the_turn(
    session_of: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def dispatch(**_: object) -> None:
        raise httpx.ConnectError("not delivered")

    monkeypatch.setattr(tool_dispatch, "dispatch_tool_locally", dispatch)
    worker = _Worker([*_start("resp_1", _make_call("a")), asyncio.Event()])
    manager = _AppManager(worker)
    manager.dies = False
    session = await session_of(manager)
    await session.send("go")
    assert await session.over() == "failed"


@pytest.mark.parametrize("asked", ["policy", "egress"])
async def test_what_a_dead_worker_asked_the_runner_is_dropped_too(
    session_of: Any, monkeypatch: pytest.MonkeyPatch, asked: str
) -> None:
    clients: list[object] = []
    dropped: list[bool] = []

    async def answer(*, harness_client: object, **_: object) -> None:
        clients.append(harness_client)
        if len(clients) == 1:
            try:
                dying.set()
                await asyncio.Event().wait()
            finally:
                dropped.append(True)

    dying = asyncio.Event()
    if asked == "policy":
        event = {"type": "policy_evaluation.requested", "evaluation_id": "e", "phase": "p"}
        monkeypatch.setattr(runner_app, "_evaluate_policy_via_omnigent", answer)
    else:
        event = {"type": "egress_ask_owner.requested", "request_id": "r", "method": "GET"}
        event |= {"host": "example.com", "path": "/"}
        monkeypatch.setattr(runner_app, "relay_egress_ask_owner", answer)
    first = _Worker([*_start("resp_1", event), dying, _DEAD])
    second = _Worker(_start("resp_2", event, _text("on"), _end("resp_2")))
    session = await session_of(_AppManager(first, second))
    await session.send("go")
    assert await session.over() == "idle"
    assert clients == [first, second] and dropped == [True]


@pytest.mark.parametrize("dies", [True, False])
async def test_a_verdict_that_did_not_reach_a_dead_worker_does_not_cancel_the_turn(
    session_of: Any, monkeypatch: pytest.MonkeyPatch, dies: bool
) -> None:
    broken = asyncio.Event()

    async def evaluate(*, on_delivery_failure: Any, **_: object) -> None:
        broken.set()
        await on_delivery_failure(_SESSION)

    monkeypatch.setattr(runner_app, "_evaluate_policy_via_omnigent", evaluate)
    event = {"type": "policy_evaluation.requested", "evaluation_id": "e", "phase": "p"}
    breaks = _DEAD if dies else asyncio.Event()  # a living worker waits for its verdict
    first = _Worker([*_start("resp_1", event), broken, breaks])
    second = _Worker(_start("resp_2", _text("on"), _end("resp_2")))
    manager = _AppManager(first, second)
    manager.dies = dies
    session = await session_of(manager)
    await session.send("go")
    assert await session.over() == ("idle" if dies else "failed")


async def test_a_second_death_fails_the_session_once_with_its_cause(session_of: Any) -> None:
    workers = [_Worker([*_start(r, _text("one")), _DEAD]) for r in ("resp_1", "resp_2")]
    third = _Worker(_start("resp_3", _text("back"), _end("resp_3")))
    session = await session_of(_AppManager(*workers, third))
    await session.send("go")
    assert await session.over() == "failed"
    failed = [e for e in session.published if e["type"] == "response.failed"]
    assert len(failed) == 1 and "the worker is gone" in json.dumps(failed)
    workers[1].dead = True  # as the real manager finds at its next lookup
    session.published.clear()
    await session.send("again")
    assert await session.over() == "idle" and session.text == "back"


async def test_a_message_sent_during_the_turn_waits_for_its_real_end(session_of: Any) -> None:
    dying, ending = asyncio.Event(), asyncio.Event()
    first = _Worker([*_start("resp_1", _text("one")), dying, _DEAD])
    second = _Worker(
        [*_start("resp_2", _text("one"), _text("two")), ending, _end("resp_2")],
        _start("resp_3", _end("resp_3")),
    )
    session = await session_of(_AppManager(first, second))
    await session.send("go")
    await session.until(lambda: first.turns)
    await session.send("queued")
    dying.set()
    await session.until(lambda: second.turns)
    assert [t["content"][-1]["id"] for t in second.turns] == ["go"]
    ending.set()
    await session.until(lambda: len(second.turns) == 2)
    assert second.turns[1]["content"][-1]["id"] == "queued"
    assert await session.over() == "idle"


async def test_a_stop_while_the_new_worker_starts_ends_the_turn_cancelled(session_of: Any) -> None:
    first = _Worker([*_start("resp_1", _text("one")), _DEAD])
    second = _Worker(_start("resp_2", _text("one"), _text("two"), _end("resp_2", "cancelled")))
    manager = _AppManager(first, second)
    starting, started = asyncio.Event(), asyncio.Event()
    lookup = manager.get_client

    async def slow_start(*args: Any, **kwargs: Any) -> _Worker:
        if first.dead and not started.is_set():
            starting.set()
            await started.wait()
        return await lookup(*args, **kwargs)

    manager.get_client = slow_start  # type: ignore[method-assign]
    session = await session_of(manager)
    await session.send("go")
    await starting.wait()
    stopping = asyncio.create_task(session.client.post(_EVENTS, json={"type": "interrupt"}))
    await session.until(lambda: _SESSION in session.app.state.interrupted_sessions)
    started.set()
    assert (await stopping).status_code == 204
    assert await session.over() == "idle"
    await session.until(lambda: {"type": "interrupt"} in second.posts and second.turns)
    assert "two" not in session.text
    assert "response.failed" not in [e["type"] for e in session.published]
