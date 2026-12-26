"""Conversations that share one harness worker and one claude-cloud bridge stay apart.

The real process manager, worker and bridge, against ``memory.py``'s fake sessions API. What a
cloud session does with a prompt is written in the prompt, after its conversation's tag.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, SandboxResourcesSpec
from omnigent.runner import session_limits
from omnigent.runtime.harnesses._shared_worker_pool import SharedWorkerHandle, SharedWorkerPool
from omnigent.runtime.harnesses.process_manager import (
    HarnessProcessManager,
    post_event,
    stream_event,
)
from omnigent.runtime.workflow import _build_acp_spawn_env
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests._helpers.polling import poll_until_async

# Real workers and bridges, whose idle windows are waited out.
pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.slow,
    pytest.mark.asyncio,
]

_CLOUD_DIR = Path(__file__).parents[2] / "integrations" / "claude-cloud-acp"
_BRIDGE = _CLOUD_DIR / "claude_cloud_acp.py"
_spec = importlib.util.spec_from_file_location("shared_cloud_memory", _CLOUD_DIR / "memory.py")
memory = importlib.util.module_from_spec(_spec)
sys.modules["shared_cloud_memory"] = memory
_spec.loader.exec_module(memory)

_TOOLS = [
    {"type": "function", "name": name, "description": name, "parameters": {"type": "object"}}
    for name in ("whoami", "sys_session_list")
]
_LIMIT_MB = 10


class Cloud(memory.FakeCloud):
    """The fake sessions API. A prompt's word after its tag says what the cloud agent does.

    ``SAY`` answers and ends the turn, ``WORK`` runs until interrupted or finished by the test,
    ``TOOL`` calls Omnigent's ``whoami``, ``ASK`` requests permission; the last two then answer
    with what they got.
    """

    def __init__(self) -> None:
        super().__init__()
        self.archived: list[str] = []
        self.interrupted: list[str] = []
        self.created: dict[str, dict] = {}
        self.servers: dict[str, list[str]] = {}
        self.asked: dict[str, str] = {}
        self.answers: dict[str, list[dict]] = {}

        class Handler(memory._Handler):
            def do_POST(handler) -> None:
                if handler.path.endswith("/archive"):
                    self.archived.append(handler.path.split("/")[-2])
                super().do_POST()

        self.RequestHandlerClass = Handler

    def session_of(self, conversation: str) -> str:
        """The cloud session created for *conversation*'s first prompt."""
        found = [s for s, body in self.created.items() if f"[{conversation}]" in json.dumps(body)]
        assert len(found) == 1, (conversation, found)
        return found[0]

    def turn(self, session: str, prompt: str, servers: list[str]) -> None:
        body = json.loads(prompt)
        if "events" in body:  # a create; a later prompt is one event
            self.created[session] = body
        self.servers[session] = servers or self.servers.get(session, [])
        what = re.findall(r"\[\w+\] ([A-Z]+)", prompt)[-1]
        if what == "SAY":
            self.finish(session, "said")
        elif what == "TOOL":
            message = {"jsonrpc": "2.0", "id": 7, "method": "tools/call"}
            message["params"] = {"name": "whoami", "arguments": {"cloud": session}}
            request = {"subtype": "mcp_message", "message": message}
            self._ask(session, {**request, "server_name": self.servers[session][0]})
        elif what == "ASK":
            request = {"subtype": "can_use_tool", "tool_name": "Bash", "tool_use_id": session}
            self._ask(session, {**request, "input": {"command": f"echo {session}"}})

    def _ask(self, session: str, request: dict) -> None:
        request_id = str(uuid.uuid4())
        self.asked[request_id] = session
        self.add(
            session, {"type": "control_request", "request_id": request_id, "request": request}
        )

    def add(self, session: str, payload: dict, source: str = "worker") -> int:
        number = super().add(session, payload, source)
        if source == "client" and payload.get("type") == "control_response":
            response = payload["response"]
            if self.asked.get(response["request_id"]) is not None:
                assert self.asked[response["request_id"]] == session
                self.answers.setdefault(session, []).append(response["response"])
                self.finish(session, "got " + json.dumps(response["response"]))
        if (payload.get("request") or {}).get("subtype") == "interrupt":
            self.interrupted.append(session)
            self.add(session, {"type": "result", "subtype": "error_during_execution"})
        return number

    def finish(self, session: str, text: str) -> None:
        content = [{"type": "text", "text": f"{session} {text}"}]
        self.add(session, {"type": "assistant", "message": {"content": content}})
        self.add(session, {"type": "result", "subtype": "success", "is_error": False})


class Turn:
    """A turn's event stream, read in the background as the runner reads it."""

    def __init__(self, stack: Stack, conversation: str, text: str, **env: Any) -> None:
        self.events: list[dict] = []
        self.conversation = conversation
        self._stack = stack
        self._changed = asyncio.Condition()
        self.task = asyncio.create_task(self._read(text, env))

    async def _read(self, text: str, env_changes: dict[str, Any]) -> None:
        manager, conversation = self._stack.manager, self.conversation
        env = self._stack.env(conversation, **env_changes)
        client = await manager.get_client(conversation, "acp", env=env)
        history = self._stack.history.setdefault(conversation, [])
        history.append(_message("user", f"[{conversation}] {text}"))
        body = {
            "type": "message",
            "role": "user",
            "model": "agent",
            "content": list(history),
            "tools": _TOOLS,
        }
        url = f"/v1/sessions/{conversation}/events"
        try:
            async with stream_event(
                manager, conversation, "acp", client, url, json=body, env=env
            ) as response:
                assert response.status_code == 200, await response.aread()
                async for line in response.aiter_lines():
                    if line.startswith("data: {"):
                        await self._take(json.loads(line[6:]), client, url)
        except Exception as exc:  # a killed worker breaks the stream
            await self._take({"type": "broken", "error": repr(exc)}, client, url)
        if self.output:
            history.append(_message("assistant", self.output))

    async def _take(self, event: dict, client: Any, url: str) -> None:
        async with self._changed:
            self.events.append(event)
            self._changed.notify_all()
        if event["type"] == "policy_evaluation.requested":
            verdict = {"type": "policy_verdict", "action": "POLICY_ACTION_UNSPECIFIED"}
            await client.post(url, json={**verdict, "evaluation_id": event["evaluation_id"]})

    async def until(self, found: Callable[[dict], bool], timeout: float = 30) -> dict:
        async def wait() -> dict:
            async with self._changed:
                while not (hits := [e for e in self.events if found(e)]):
                    assert not self.task.done(), self.events
                    await self._changed.wait()
                return hits[0]

        return await asyncio.wait_for(wait(), timeout)

    async def tool_call(self) -> dict:
        event = await self.until(
            lambda e: (e.get("item") or {}).get("status") == "action_required"
        )
        return event["item"]

    async def started(self) -> None:
        """The cloud session exists and its turn runs."""
        await self.until(lambda e: "claude.ai/code/" in json.dumps(e))

    async def end(self, timeout: float = 40) -> str:
        """Wait the turn out; its last event's type."""
        await asyncio.wait_for(asyncio.shield(self.task), timeout)
        return self.events[-1]["type"]

    @property
    def output(self) -> str:
        return "".join(
            e["delta"] for e in self.events if e["type"] == "response.output_text.delta"
        )

    @property
    def error(self) -> str:
        return json.dumps([e for e in self.events if e["type"] in ("response.failed", "broken")])


def _message(role: str, text: str) -> dict:
    block = "output_text" if role == "assistant" else "input_text"
    return {"type": "message", "role": role, "content": [{"type": block, "text": text}]}


class Stack:
    """A process manager whose sessions run the claude-cloud agent against the fake cloud."""

    def __init__(self, cloud: Cloud, root: Path, manager: HarnessProcessManager) -> None:
        self.cloud, self.root, self.manager = cloud, root, manager
        self.history: dict[str, list[dict]] = {}

    def env(
        self,
        conversation: str,
        *,
        shared: bool = True,
        os_env: OSEnvSpec | None = None,
        workspace: str | None = None,
        name: str = "Claude Cloud",
        model: str | None = None,
        command: str | None = None,
        **config: str,
    ) -> dict[str, str]:
        workdir = self.root / (workspace or f"workspace-{conversation}")
        workdir.mkdir(exist_ok=True)
        agent: dict[str, object] = {
            "name": name,
            "command": command or f"{sys.executable} {_BRIDGE}",
            "inject_system_prompt": False,
            "cancel_on_abandon": False,
            "env_passthrough": [
                n for n in os.environ if n.startswith(("CLAUDE_CLOUD_", "OMNIGENT_CLOUD_"))
            ],
        }
        if shared:
            agent["shared_worker"] = True
        spec = AgentSpec(
            spec_version=1,
            name="agent",
            executor=ExecutorSpec(
                type="omnigent",
                model=model,
                config={"harness": "acp:claude-cloud", "acp_agent": agent, **config},
            ),
            os_env=os_env,
        )
        return _build_acp_spawn_env(spec, cwd=workdir)

    def turn(self, conversation: str, text: str, **env: Any) -> Turn:
        return Turn(self, conversation, text, **env)

    async def say(self, conversation: str, **env: Any) -> Turn:
        """A whole turn that must succeed."""
        turn = self.turn(conversation, "SAY", **env)
        assert await turn.end() == "response.completed", turn.events
        assert f"{self.cloud.session_of(conversation)} said" in turn.output, turn.output
        return turn

    async def send(self, conversation: str, **event: Any) -> None:
        client = self.manager.registered_client(conversation)
        assert client is not None
        response = await post_event(
            self.manager,
            conversation,
            "any",
            client,
            f"/v1/sessions/{conversation}/events",
            json=event,
            timeout=40,
        )
        assert response.status_code < 300, response.text

    def workers(self) -> list[int]:
        """The pids of the worker processes this manager runs."""
        return _children(os.getpid(), "omnigent.runtime.harnesses._runner")

    def bridges(self) -> list[int]:
        return [b for w in self.workers() for b in _children(w, "claude_cloud_acp.py")]


def _children(parent: int, name: str) -> list[int]:
    found = []
    for task in Path(f"/proc/{parent}/task").glob("*/children"):
        with contextlib.suppress(OSError):
            for pid in map(int, task.read_text().split()):
                if name in Path(f"/proc/{pid}/cmdline").read_text():
                    found.append(pid)
    return found


@pytest.fixture
def cloud() -> Iterator[Cloud]:
    fake = Cloud()
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    yield fake
    fake.shutdown()
    fake.server_close()


@pytest_asyncio.fixture
async def stack(
    cloud: Cloud, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Stack]:
    monkeypatch.setenv("CLAUDE_CLOUD_API_BASE", f"http://127.0.0.1:{cloud.server_address[1]}")
    monkeypatch.setenv("CLAUDE_CLOUD_TOKEN", "fake")
    monkeypatch.setenv("CLAUDE_CLOUD_IDLE_EXIT_S", "0")
    monkeypatch.setenv("CLAUDE_CLOUD_REMOTE_URL", "https://github.com/example/default")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # idle notes land here
    sockets = Path(tempfile.gettempdir()) / f"omni-shared-{uuid.uuid4().hex[:8]}"
    manager = HarnessProcessManager(tmp_parent=sockets)
    await manager.start(sweep_orphans=False)
    running = Stack(cloud, tmp_path, manager)
    try:
        yield running
        await manager.shutdown()
        assert running.workers() == []
    finally:
        await manager.shutdown()
        shutil.rmtree(sockets, ignore_errors=True)


async def test_two_turns_at_once_keep_their_tool_calls_apart_and_cancel_alone(
    stack: Stack,
) -> None:
    a, b = stack.turn("a", "TOOL"), stack.turn("b", "TOOL")
    calls = {turn.conversation: await turn.tool_call() for turn in (a, b)}

    assert len(stack.workers()) == 1 and len(stack.bridges()) == 1
    for turn in (a, b):
        session = stack.cloud.session_of(turn.conversation)
        assert json.loads(calls[turn.conversation]["arguments"]) == {"cloud": session}

    await stack.send("a", type="interrupt")
    await a.end()
    await stack.send(
        "b", type="tool_result", call_id=calls["b"]["call_id"], output="you are session b"
    )

    assert await b.end() == "response.completed", b.events
    assert "you are session b" in b.output
    assert stack.cloud.interrupted == [stack.cloud.session_of("a")]
    assert "you are session b" not in json.dumps(a.events)


# The real bridge, with a keepalive that fits the tests' watchdogs.
_FAST_KEEPALIVE = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("claude_cloud_acp", sys.argv.pop(1))
bridge = importlib.util.module_from_spec(spec)
sys.modules["claude_cloud_acp"] = bridge
spec.loader.exec_module(bridge)
bridge.KEEPALIVE_S = 0.3
bridge.serve()
"""


def _working_turn(
    stack: Stack, monkeypatch: pytest.MonkeyPatch, *, stall_s: float, tool_stall_s: float
) -> Turn:
    """A turn on a worker whose watchdogs, 4 s idle and 5 s in all, fit in a test.

    The idle one stays above the 2 s in which the executor notices a prompt's answer.
    """
    monkeypatch.setenv("HARNESS_TURN_TIMEOUT_S", "4")
    monkeypatch.setenv("HARNESS_TURN_ABSOLUTE_TIMEOUT_S", "5")
    monkeypatch.setenv("CLAUDE_CLOUD_STALL_TIMEOUT_S", str(stall_s))
    monkeypatch.setenv("OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S", str(tool_stall_s))
    script = stack.root / "fast_keepalive.py"
    script.write_text(_FAST_KEEPALIVE)
    return stack.turn("a", "WORK", command=f"{sys.executable} {script} {_BRIDGE}")


def _call_tool(stack: Stack) -> str:
    session = stack.cloud.session_of("a")
    call = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "make"}}
    stack.cloud.add(session, {"type": "assistant", "message": {"content": [call]}})
    return session


async def test_a_silent_tool_call_outlives_the_stall_limit_and_the_turn_watchdogs(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = _working_turn(stack, monkeypatch, stall_s=1, tool_stall_s=60)
    await turn.started()
    session = _call_tool(stack)
    await asyncio.sleep(10)  # past the stall limit, the idle window and the absolute limit
    assert not turn.task.done(), turn.events

    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "built"}
    stack.cloud.add(session, {"type": "user", "message": {"content": [result]}})
    stack.cloud.finish(session, "is done")

    assert await turn.end() == "response.completed", turn.events
    assert "is done" in turn.output


async def test_a_wedged_tool_call_fails_the_turn_with_its_name(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = _working_turn(stack, monkeypatch, stall_s=1, tool_stall_s=7)
    await turn.started()
    _call_tool(stack)

    assert await turn.end() == "response.failed", turn.events
    assert "made no progress for 7s with open tool call(s) Bash (toolu_1)" in turn.error


async def test_a_keepalive_without_an_open_tool_does_not_hold_off_the_watchdog(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn = _working_turn(stack, monkeypatch, stall_s=60, tool_stall_s=60)
    await turn.started()

    assert await turn.end() == "response.failed", turn.events
    assert "idle watchdog" in turn.error


async def test_session_resumes_after_two_idle_watchdog_expiries(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cloud session that trips the idle watchdog twice still resumes in place."""
    first = _working_turn(stack, monkeypatch, stall_s=60, tool_stall_s=60)
    await first.started()
    session = stack.cloud.session_of("a")
    assert await first.end() == "response.failed", first.events
    assert "idle watchdog" in first.error

    # Simulate Omnigent dropping failed turn output before the first resume.
    stack.history["a"] = [m for m in stack.history["a"] if m["role"] == "user"]
    second = _working_turn(stack, monkeypatch, stall_s=60, tool_stall_s=60)
    await second.started()
    assert await second.end() == "response.failed", second.events
    assert "idle watchdog" in second.error

    # Second resume: the cloud session finishes its turn and is mirrored in place,
    # then the follow-up message runs on the same cloud session.
    stack.history["a"] = [m for m in stack.history["a"] if m["role"] == "user"]
    script = stack.root / "fast_keepalive.py"
    third = stack.turn("a", "SAY", command=f"{sys.executable} {script} {_BRIDGE}")
    await third.started()
    stack.cloud.finish(session, "recovered after two watchdogs")

    assert await third.end() == "response.completed", third.error
    assert "recovered after two watchdogs" in third.output
    assert "said" in third.output
    assert list(stack.cloud.created) == [session]
    assert stack.cloud.interrupted == []


async def test_each_permission_answer_reaches_the_session_that_asked(stack: Stack) -> None:
    turns = {name: stack.turn(name, "ASK") for name in ("a", "b")}
    cards = {
        name: await turn.until(lambda e: e["type"] == "response.elicitation_request")
        for name, turn in turns.items()
    }
    # The later card is answered first, while the other is still open.
    for name, choice in (("b", "Allow"), ("a", "Reject")):
        assert stack.cloud.session_of(name) in json.dumps(cards[name])
        card = cards[name]
        await stack.send(
            name,
            type="approval",
            elicitation_id=card["elicitation_id"],
            action="accept",
            content=_choice(card, choice),
        )
        assert await turns[name].end() == "response.completed", turns[name].events

    decided = {name: stack.cloud.answers[stack.cloud.session_of(name)] for name in turns}
    assert [d["behavior"] for d in decided["b"]] == ["allow"]
    assert [d["behavior"] for d in decided["a"]] == ["deny"]


def _choice(card: dict, label: str) -> dict:
    """The form content that picks *label* on a permission card."""
    schema = card["params"].get("requestedSchema") or card["params"]["requested_schema"]
    (field,) = schema["properties"]
    return {field: label}


async def test_releasing_one_conversation_leaves_the_others_and_its_cloud_turn_running(
    stack: Stack,
) -> None:
    a, b = stack.turn("a", "WORK"), stack.turn("b", "WORK")
    await a.started()
    await b.started()
    worker = stack.workers()

    await stack.manager.release("a")
    await a.end()
    stack.cloud.finish(stack.cloud.session_of("b"), "b is done")

    assert await b.end() == "response.completed", b.events
    assert "b is done" in b.output
    assert stack.workers() == worker
    assert stack.cloud.interrupted == []
    # The released session's work went on, and its next message picks it up.
    stack.cloud.finish(stack.cloud.session_of("a"), "worked on alone")
    again = stack.turn("a", "SAY")
    assert await again.end() == "response.completed", again.events
    assert "worked on alone" in again.output
    assert stack.workers() == worker


async def test_a_failed_turn_leaves_the_others_running(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CLOUD_REMOTE_URL")  # so a session must name its repository
    repo = {"acp_session_cloud_remote_url": "https://github.com/example/b"}
    b = stack.turn("b", "WORK", **repo)
    await b.started()
    bridges = stack.bridges()

    a = stack.turn("a", "SAY")
    assert await a.end() == "response.failed"
    assert "no repository for the cloud session" in a.error

    stack.cloud.finish(stack.cloud.session_of("b"), "b is done")
    assert await b.end() == "response.completed", b.events
    assert "b is done" in b.output and stack.bridges() == bridges


async def test_a_permission_left_open_by_a_released_session_is_asked_again(stack: Stack) -> None:
    b = stack.turn("b", "WORK")
    a = stack.turn("a", "ASK")
    await a.until(lambda e: e["type"] == "response.elicitation_request")
    await b.started()

    await stack.manager.release("a")
    await a.end()
    assert stack.cloud.session_of("a") not in stack.cloud.answers

    again = stack.turn("a", "ASK")
    card = await again.until(lambda e: e["type"] == "response.elicitation_request")
    await stack.send(
        "a",
        type="approval",
        elicitation_id=card["elicitation_id"],
        action="accept",
        content=_choice(card, "Allow"),
    )
    session = stack.cloud.session_of("a")
    await poll_until_async(lambda: stack.cloud.answers.get(session))
    assert [d["behavior"] for d in stack.cloud.answers[session]] == ["allow"]


async def test_archiving_one_session_ends_only_its_own_cloud_session(stack: Stack) -> None:
    await stack.say("a")
    b = stack.turn("b", "WORK")
    await b.started()

    await stack.send("a", type="session_ended")

    assert stack.cloud.archived == [stack.cloud.session_of("a")]
    stack.cloud.finish(stack.cloud.session_of("b"), "unharmed")
    assert await b.end() == "response.completed", b.events


@pytest.mark.parametrize("victim", ["bridge", "worker"])
async def test_a_killed_process_fails_every_turn_and_the_next_messages_recover(
    stack: Stack, victim: str
) -> None:
    turns = [stack.turn(name, "WORK") for name in ("a", "b", "c")]
    for turn in turns:
        await turn.started()
    (pid,) = stack.bridges() if victim == "bridge" else stack.workers()

    os.kill(pid, signal.SIGKILL)

    for turn in turns:
        assert await turn.end() in ("response.failed", "broken", "response.error"), turn.events
        if victim == "bridge":
            assert "ACP subprocess closed stdout" in turn.error, turn.events
    assert len(stack.cloud.created) == 3
    # A broken stream can be seen a moment before the exit itself, for any worker.
    await _reaped(pid)
    entries = stack.manager._entries.values()
    if victim == "worker":
        await poll_until_async(lambda: all(e.process.returncode is not None for e in entries))
    for turn in turns:
        stack.cloud.finish(stack.cloud.session_of(turn.conversation), "finished meanwhile")
    after = [stack.turn(turn.conversation, "SAY") for turn in turns]
    for turn in after:
        assert await turn.end() == "response.completed", turn.events
        assert f"{stack.cloud.session_of(turn.conversation)} said" in turn.output
    assert len(stack.cloud.created) == 3  # nobody lost its cloud session
    assert len(stack.workers()) == 1 and len(stack.bridges()) == 1


async def _reaped(pid: int) -> None:
    """Wait until its parent has collected the killed process, so it knows of the death."""
    await poll_until_async(lambda: not Path(f"/proc/{pid}").exists())


async def _released(stack: Stack, *conversations: str) -> None:
    await poll_until_async(
        lambda: all(stack.manager.worker_released(c) for c in conversations), timeout_s=30
    )


async def test_the_worker_leaves_only_once_every_conversation_is_idle(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CLOUD_IDLE_EXIT_S", "1")
    busy = stack.turn("busy", "WORK")
    await busy.started()
    await stack.say("a")
    await stack.manager.get_client("untouched", "acp", env=stack.env("untouched"))
    with pytest.raises(TimeoutError):  # longer than the idle window and its poll
        await asyncio.wait_for(stack.manager._entries["a"].process.wait(), timeout=3)
    assert len(stack.bridges()) == 1
    assert not stack.manager.worker_released("a")

    stack.cloud.finish(stack.cloud.session_of("busy"), "done")
    assert await busy.end() == "response.completed"

    await _released(stack, "busy", "a", "untouched")
    assert stack.workers() == []
    # An archive after that still reaches the right cloud session.
    client = await stack.manager.get_client("a", "acp", env=stack.env("a"))
    response = await client.post("/v1/sessions/a/events", json={"type": "session_ended"})
    assert response.status_code == 204, response.text
    assert stack.cloud.archived == [stack.cloud.session_of("a")]


# Spread over the whole exit: from before the bridge decides to after the worker is gone.
@pytest.mark.parametrize("delays", [(0.7, 1.3), (0.9, 1.6), (1.1, 2.0)])
async def test_messages_and_new_conversations_during_the_exit_get_a_fresh_worker(
    stack: Stack, monkeypatch: pytest.MonkeyPatch, delays: tuple[float, ...]
) -> None:
    monkeypatch.setenv("CLAUDE_CLOUD_IDLE_EXIT_S", "1")
    for round_number, delay in enumerate(delays):
        await stack.say("old")
        await asyncio.sleep(delay)
        await asyncio.gather(stack.say("old"), stack.say(f"new{round_number}"))
    assert len(stack.cloud.created) == 3
    # Each message ran once: nothing was lost, or sent again after it had arrived.
    said = [
        event
        for event in stack.cloud.events[stack.cloud.session_of("old")]
        if event["source"] == "client" and event["payload"].get("type") == "user"
    ]
    assert len(said) == 4


async def test_a_changed_setting_reattaches_only_that_conversation(stack: Stack) -> None:
    policy = {"os_env": OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none"))}
    b = stack.turn("b", "WORK", **policy)
    await b.started()
    await stack.say("a", **policy)
    (worker,) = stack.workers()
    changes: list[dict[str, str]] = [
        {"permission_mode": "bypassPermissions"},
        {"model": "haiku", "permission_mode": "bypassPermissions"},
        {"workspace": "elsewhere"},
        {"acp_session_cloud_environment_id": "env_01Changed00"},
    ]
    client = stack.manager.registered_client("a")
    for change in changes:
        fresh = await stack.manager.get_client("a", "acp", env=stack.env("a", **policy, **change))
        assert fresh is not client, change
        assert (
            await stack.manager.get_client("a", "acp", env=stack.env("a", **policy, **change))
            is fresh
        )
        client = fresh
    await stack.say("a", **policy)

    stack.cloud.finish(stack.cloud.session_of("b"), "never noticed")
    assert await b.end() == "response.completed", b.events
    assert stack.workers() == [worker]


async def test_each_session_starts_from_its_own_repo_ref_and_environment(stack: Stack) -> None:
    source = {
        "acp_session_cloud_remote_url": "https://github.com/example/one",
        "acp_session_cloud_ref": "one-branch",
        "acp_session_cloud_environment_id": "env_01OneOneOne",
    }
    await stack.say("one", **source)  # it starts the shared processes
    await stack.say("two", acp_session_cloud_remote_url="https://github.com/example/two")
    await stack.say("plain")

    def start(name: str) -> tuple[str, str | None, str | None]:
        body = stack.cloud.created[stack.cloud.session_of(name)]
        (git,) = body["config"]["sources"]
        return git["url"], git.get("revision"), body.get("environment_id")

    assert start("one") == ("https://github.com/example/one", "one-branch", "env_01OneOneOne")
    assert start("two") == ("https://github.com/example/two", None, None)
    assert start("plain") == ("https://github.com/example/default", None, None)
    (bridge,) = stack.bridges()
    environment = Path(f"/proc/{bridge}/environ").read_text()
    for private in ("example/one", "one-branch", "env_01OneOneOne", "OMNIGENT_SESSION_ID"):
        assert private not in environment


async def test_a_deleted_workspace_breaks_only_its_own_conversation(stack: Stack) -> None:
    await stack.say("first")
    shutil.rmtree(stack.root / "workspace-first")

    await stack.say("second")
    (bridge,) = stack.bridges()
    os.kill(bridge, signal.SIGKILL)
    await _reaped(bridge)

    await stack.say("second")
    assert len(stack.workers()) == 1


@pytest.mark.parametrize("why", ["not opted in", "sandboxed", "limited", "limited runner"])
async def test_sessions_that_may_not_share_get_a_worker_each(
    stack: Stack, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    unconfined = OSEnvSandboxSpec(type="none")
    settings: dict[str, Any] = {"os_env": OSEnvSpec(sandbox=unconfined)}
    if why == "not opted in":
        settings["shared"] = False
    elif why == "sandboxed":
        settings["os_env"] = OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap"))
    elif why == "limited":
        unconfined.resources = SandboxResourcesSpec(memory_max="4G")
    else:
        monkeypatch.setattr(session_limits, "runner_has_session_slice", lambda: True)

    for name in ("a", "b"):
        await stack.manager.get_client(name, "acp", env=stack.env(name, **settings))
    assert len(stack.workers()) == 2

    del settings["os_env"]
    monkeypatch.setattr(session_limits, "runner_has_session_slice", lambda: False)
    settings["shared"] = True
    for name in ("c", "d"):
        await stack.manager.get_client(name, "acp", env=stack.env(name, **settings))
    assert len(stack.workers()) == 3


async def test_an_attach_given_up_halfway_leaves_no_worker_after_the_shutdown(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    attaching = asyncio.Event()

    async def never_taken_in(*_: Any) -> None:
        attaching.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(SharedWorkerPool, "_take_in", staticmethod(never_taken_in))
    monkeypatch.setattr(SharedWorkerHandle, "terminate", lambda _self: None)  # its stop is lost
    attach = asyncio.create_task(stack.manager.get_client("a", "acp", env=stack.env("a")))
    await attaching.wait()
    attach.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attach
    assert len(stack.workers()) == 1

    await stack.manager.shutdown()

    assert stack.workers() == []


async def test_agents_that_differ_in_more_than_the_session_get_a_worker_each(stack: Stack) -> None:
    await stack.manager.get_client("a", "acp", env=stack.env("a"))
    await stack.manager.get_client("b", "acp", env=stack.env("b", name="Other Cloud"))
    await stack.manager.get_client(
        "c", "acp", env={**stack.env("c"), "SOMETHING_NEW": "only for c"}
    )

    assert len(stack.workers()) == 3


async def test_one_more_working_session_costs_at_most_ten_megabytes(stack: Stack) -> None:
    def megabytes() -> float:
        (worker,) = stack.workers()
        return sum(p["kb"] for p in memory.processes(worker)) / 1024

    async def settled() -> float:
        """The size once it holds still: a turn imports and starts some things late."""
        seen = [megabytes()]

        def still() -> bool:
            seen.append(megabytes())
            return len(seen) > 4 and max(seen[-4:]) - min(seen[-4:]) < 0.2

        await poll_until_async(still, timeout_s=30, interval_s=0.5)
        return seen[-1]

    turns = [stack.turn("c0", "WORK")]
    await turns[0].started()
    one = await settled()
    turns += [stack.turn(f"c{number}", "WORK") for number in range(1, 10)]
    for turn in turns:
        await turn.started()
    ten = await settled()

    each = (ten - one) / 9
    print(f"worker tree: 1 session {one:.1f} MB, 10 sessions {ten:.1f} MB, {each:.2f} MB each")
    assert len(stack.bridges()) == 1
    assert each <= _LIMIT_MB
