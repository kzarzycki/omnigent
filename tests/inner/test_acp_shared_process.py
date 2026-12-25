"""One ACP agent process, several conversations: every message reaches the one it is for."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from omnigent.debug_logging import current_session_id_scope
from omnigent.inner import acp_shared_process
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.acp_shared_process import AgentProcessHandle, SharedAgentProcesses
from omnigent.inner.executor import ExecutorError, TurnComplete

pytestmark = pytest.mark.asyncio

_DETACHED = {"omnigentSessionDetached": {"method": "_fake/detached"}}


class FakeAgent:
    """The agent's end of the pipes, played by the test."""

    def __init__(self) -> None:
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.returncode: int | None = None
        self.received: list[dict] = []
        self.stopped: list[str] = []
        self.stdin_closed = False
        self._exited = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.received.append(json.loads(data))

    async def drain(self) -> None: ...

    def close(self) -> None:
        self.stdin_closed = True

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode

    async def says(self, **message: Any) -> None:
        self.stdout.feed_data((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        await _settle()

    async def answers(self, method: str, result: dict | None = None, **reply: Any) -> None:
        """Answer the oldest unanswered *method* request."""
        request = next(m for m in self.received if m.get("method") == method)
        self.received.remove(request)
        body = reply or {"result": result if result is not None else {}}
        await self.says(id=request["id"], **body)

    async def exits(self, status: int) -> None:
        self.returncode = status
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self._exited.set()
        await _settle()

    def sent(self, method: str) -> list[dict]:
        return [m for m in self.received if m.get("method") == method]


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> list[FakeAgent]:
    """The agents spawned so far, in order; their process trees are only noted as stopped."""
    agents: list[FakeAgent] = []

    async def spawn(*command: str, cwd: str, **_: Any) -> FakeAgent:
        assert cwd == tempfile.gettempdir()
        agents.append(FakeAgent())
        return agents[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    for name in ("terminate_tree", "kill_tree"):
        monkeypatch.setattr(
            acp_shared_process._proc, name, lambda agent, name=name: agent.stopped.append(name)
        )
    return agents


async def _open(
    processes: SharedAgentProcesses, *, cancel_on_close: bool = True, **env: str
) -> AgentProcessHandle:
    return await processes.open(("agent",), env, cancel_on_close=cancel_on_close)


def _ask(handle: AgentProcessHandle, request_id: int, method: str, **params: Any) -> None:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    handle.stdin.write((json.dumps(message) + "\n").encode())


async def _heard(handle: AgentProcessHandle) -> list[dict]:
    """What has reached this conversation since the last look."""
    await _settle()
    data = bytes(handle.stdout._buffer)
    handle.stdout._buffer.clear()
    return [json.loads(line) for line in data.splitlines()]


async def _session(agent: FakeAgent, handle: AgentProcessHandle, session_id: str) -> None:
    _ask(handle, 1, "session/new")
    await agent.answers("session/new", {"sessionId": session_id})
    assert [m["result"] for m in await _heard(handle)] == [{"sessionId": session_id}]


async def _initialized(agent: FakeAgent, handle: AgentProcessHandle, **capabilities: Any) -> None:
    _ask(handle, 0, "initialize")
    await agent.answers("initialize", {"agentCapabilities": capabilities})
    await _heard(handle)


async def test_equal_request_ids_get_their_own_answers(started: list[FakeAgent]) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    _ask(a, 5, "x/first")
    _ask(b, 5, "x/second")

    await agent.answers("x/second", {"for": "b"})
    await agent.answers("x/first", {"for": "a"})

    assert await _heard(a) == [{"jsonrpc": "2.0", "id": 5, "result": {"for": "a"}}]
    assert await _heard(b) == [{"jsonrpc": "2.0", "id": 5, "result": {"for": "b"}}]


async def test_initialize_reaches_the_agent_once(started: list[FakeAgent]) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    _ask(a, 1, "initialize")
    _ask(b, 9, "initialize")
    assert len(agent.sent("initialize")) == 1

    await agent.answers("initialize", {"agentCapabilities": {"x": 1}})
    late = await _open(processes)
    _ask(late, 4, "initialize")

    for handle, request_id in ((a, 1), (b, 9), (late, 4)):
        (answer,) = await _heard(handle)
        assert (answer["id"], answer["result"]) == (request_id, {"agentCapabilities": {"x": 1}})
    assert agent.sent("initialize") == []


async def test_a_failed_initialize_is_asked_again(started: list[FakeAgent]) -> None:
    processes = SharedAgentProcesses()
    a = await _open(processes)
    (agent,) = started
    _ask(a, 1, "initialize")
    await agent.answers("initialize", error={"code": 1, "message": "no"})
    assert (await _heard(a))[0]["error"]["message"] == "no"

    _ask(a, 2, "initialize")

    assert len(agent.sent("initialize")) == 1


async def test_nobody_joins_a_process_that_a_conversation_gave_up_waiting_for(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    _ask(a, 1, "initialize")
    _ask(b, 1, "initialize")

    a.terminate()
    await _open(processes)

    assert len(started) == 2
    await started[0].answers("initialize", {"ok": True})
    assert (await _heard(b))[0]["result"] == {"ok": True}
    assert await _heard(a) == []


async def test_an_update_ahead_of_the_session_answer_reaches_its_conversation(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    _ask(a, 1, "session/new")
    _ask(b, 1, "session/new")
    first, second = agent.sent("session/new")
    for session_id in ("s-b", "s-a", "s-nobody"):
        await agent.says(method="session/update", params={"sessionId": session_id})
    assert await _heard(a) == await _heard(b) == []

    await agent.says(id=second["id"], result={"sessionId": "s-b"})
    await agent.says(id=first["id"], result={"sessionId": "s-a"})

    for handle, session_id in ((a, "s-a"), (b, "s-b")):
        update, answer = await _heard(handle)
        assert update["params"] == {"sessionId": session_id}
        assert answer["result"] == {"sessionId": session_id}


async def test_a_session_id_the_client_chose_is_routed_from_the_request_on(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    _ask(a, 1, "session/new", sessionId="mine")
    _ask(b, 1, "session/new")

    await started[0].says(method="session/update", params={"sessionId": "mine"})

    assert len(await _heard(a)) == 1 and await _heard(b) == []


async def test_agent_requests_and_their_answers_keep_the_agents_ids(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    await _session(agent, a, "s-a")
    await _session(agent, b, "s-b")
    for request_id, session_id in ((1, "s-a"), ("1", "s-b")):
        await agent.says(
            id=request_id, method="session/request_permission", params={"sessionId": session_id}
        )

    assert [m["id"] for m in await _heard(a)] == [1]
    assert [m["id"] for m in await _heard(b)] == ["1"]
    agent.received.clear()
    b.stdin.write(b'{"jsonrpc": "2.0", "id": "1", "result": {"by": "b"}}\n')
    a.stdin.write(b'{"jsonrpc": "2.0", "id": 1, "result": {"by": "a"}}\n')
    assert [(m["id"], m["result"]["by"]) for m in agent.received] == [("1", "b"), (1, "a")]


async def test_closing_one_handle_tells_the_agent_which_session_went(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    await _initialized(agent, a, **_DETACHED)
    await _session(agent, a, "s-a")
    await _session(agent, b, "s-b")
    _ask(a, 2, "session/prompt", sessionId="s-a")
    await agent.says(id=77, method="session/request_permission", params={"sessionId": "s-a"})
    agent.received.clear()

    a.terminate()

    assert agent.received == [
        {"jsonrpc": "2.0", "method": "_fake/detached", "params": {"sessionId": "s-a"}}
    ]
    assert agent.stopped == [] and not agent.stdin_closed
    assert await a.wait() == a.returncode == -signal.SIGTERM
    assert b.returncode is None
    # What the agent still sends about it is for nobody, and not for the one left either.
    await agent.says(method="session/update", params={"sessionId": "s-a"})
    await agent.says(method="session/update", params={"sessionId": "s-b"})
    assert [m["params"] for m in await _heard(b)] == [{"sessionId": "s-b"}]


@pytest.mark.parametrize(
    ("cancel_on_close", "prompting", "cancelled"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
async def test_an_agent_that_knows_no_detach_has_only_a_running_prompt_cancelled(
    started: list[FakeAgent], cancel_on_close: bool, prompting: bool, cancelled: bool
) -> None:
    processes = SharedAgentProcesses()
    a = await _open(processes, cancel_on_close=cancel_on_close)
    b = await _open(processes)
    (agent,) = started
    await _session(agent, a, "s-a")
    await _session(agent, b, "s-b")
    _ask(b, 2, "session/prompt", sessionId="s-b")
    if prompting:
        _ask(a, 2, "session/prompt", sessionId="s-a")
    await agent.says(id=77, method="session/request_permission", params={"sessionId": "s-a"})

    a.kill()

    expected = [{"sessionId": "s-a"}] if cancelled else []
    assert [m["params"] for m in agent.sent("session/cancel")] == expected
    # It would wait for ever on a card nobody holds.
    assert agent.received[-1] == {
        "jsonrpc": "2.0",
        "id": 77,
        "result": {"outcome": {"outcome": "cancelled"}},
    }


async def test_a_session_opened_for_a_closed_handle_is_let_go(started: list[FakeAgent]) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    await _initialized(agent, b, **_DETACHED)
    _ask(a, 1, "session/new")
    a.terminate()

    await agent.answers("session/new", {"sessionId": "s-late"})
    await agent.says(method="session/update", params={"sessionId": "s-late"})

    assert [m["params"] for m in agent.sent("_fake/detached")] == [{"sessionId": "s-late"}]
    assert await _heard(b) == []


async def test_the_last_handle_out_ends_the_process_and_the_next_starts_another(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    a.terminate()
    b.terminate()
    agent = started[0]
    assert agent.stopped == ["terminate_tree"] and agent.stdin_closed
    assert b.returncode is None  # it sees the real exit
    b.kill()
    assert agent.stopped == ["terminate_tree", "kill_tree"]

    c = await _open(processes)
    await agent.exits(-9)

    assert len(started) == 2 and c.returncode is None
    assert await b.wait() == -9


async def test_an_exit_reaches_every_handle_with_the_same_status(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    handles = [await _open(processes) for _ in range(3)]

    await started[0].exits(75)

    for handle in handles:
        assert handle.stdout.at_eof() and handle.returncode == await handle.wait() == 75
        with pytest.raises(ConnectionResetError):
            _ask(handle, 1, "session/new")
    await _open(processes)
    assert len(started) == 2


async def test_another_command_or_environment_gets_its_own_process(
    started: list[FakeAgent],
) -> None:
    processes = SharedAgentProcesses()
    await _open(processes, X="1")
    await _open(processes, X="1")
    await _open(processes, X="2")
    await processes.open(("agent", "--other"), {"X": "1"}, cancel_on_close=True)

    assert len(started) == 3


async def test_noise_from_the_agent_ends_nobodys_turn(started: list[FakeAgent]) -> None:
    processes = SharedAgentProcesses()
    a, b = await _open(processes), await _open(processes)
    (agent,) = started
    _ask(b, 1, "x/pending")
    agent.stdout.feed_data(b"not json\n\n[1]\n" + b'{"id": [], "result": 1}\n')
    await agent.says(id=999, result={})
    await agent.answers("x/pending", {"still": "routed"})
    assert [m["result"] for m in await _heard(b)] == [{"still": "routed"}]
    await _session(agent, a, "s-a")

    agent.stderr.feed_data(b"no API key\n")
    await _settle()

    assert bytes(b.stderr._buffer) == b"no API key\n"  # still starting: it may need to know why
    assert not a.stderr._buffer


# ---- the executor on a shared process ----

# Leaves idle the first time it gets the message named in argv, without answering it.
_LEAVING_AGENT = r"""
import json, os, sys
leave_on, marker = sys.argv[1], sys.argv[2]
sessions = 0
models = {}
def send(**m):
    print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method, mid = m.get("method"), m.get("id")
    sessions += method == "session/new"
    if method == leave_on and sessions >= 2 and not os.path.exists(marker):
        open(marker, "w").close()
        os._exit(75)
    if method == "initialize":
        send(id=mid, result={"agentCapabilities": {"omnigentIdleExit": {"status": 75}}})
    elif method == "session/new":
        catalog = {"availableModels": [{"modelId": "m1"}, {"modelId": "m2"}]}
        send(id=mid, result={"sessionId": "s%d-%d" % (os.getpid(), sessions), "models": catalog})
    elif method == "session/set_model":
        models[m["params"]["sessionId"]] = m["params"]["modelId"]
        send(id=mid, result={})
    elif method == "session/prompt":
        model = models.get(m["params"]["sessionId"])
        text = m["params"]["prompt"][0]["text"] + " on " + str(model)
        text = str(os.environ.get("OMNIGENT_SESSION_ID")) + " " + text
        send(method="session/update", params={"sessionId": m["params"]["sessionId"], "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}})
        send(id=mid, result={"stopReason": "end_turn"})
    elif mid is not None:
        send(id=mid, result={})
"""


async def _turn(executor: AcpExecutor, session_id: str) -> list[Any]:
    with current_session_id_scope(session_id):
        messages = [{"role": "user", "content": f"hello from {session_id}"}]
        return [event async for event in executor.run_turn(messages, [], "")]


async def test_a_message_right_after_the_agent_died_goes_to_a_new_process(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_LEAVING_AGENT)
    processes = SharedAgentProcesses()
    executor = AcpExecutor(
        AcpAgentConfig(command=f"{sys.executable} {script} never unused", omnigent_mcp=False),
        cwd=str(tmp_path),
        open_shared_process=processes.open,
    )
    try:
        await _turn(executor, "conv_a")
        assert isinstance(executor._proc, AgentProcessHandle)
        dead = executor._proc.agent
        dead.ended = True  # its output closed, and its exit status is not in yet

        events = await _turn(executor, "conv_a")

        assert isinstance(events[-1], TurnComplete), events
        assert executor._proc.agent is not dead
    finally:
        await executor.close()
        dead.process.kill()
        await dead.process.wait()


@pytest.mark.parametrize("leave_on", ["session/new", "session/set_model", "session/prompt"])
async def test_a_conversation_that_joins_a_leaving_agent_is_served_by_the_next(
    tmp_path: Path, leave_on: str
) -> None:
    script = tmp_path / "agent.py"
    script.write_text(_LEAVING_AGENT)
    processes = SharedAgentProcesses()
    executors = [
        AcpExecutor(
            AcpAgentConfig(
                command=f"{sys.executable} {script} {leave_on} {tmp_path / 'left'}",
                model="m2",
                omnigent_mcp=False,
            ),
            cwd=str(tmp_path),
            open_shared_process=processes.open,
        )
        for _ in range(2)
    ]
    try:
        first = await _turn(executors[0], "conv_a")
        second = await _turn(executors[1], "conv_b")
    finally:
        for executor in executors:
            await executor.close()

    assert (tmp_path / "left").exists()
    assert not [e for e in first + second if isinstance(e, ExecutorError)]
    # The shared agent's environment names no session, not even the one that started it.
    for events, conversation in ((first, "conv_a"), (second, "conv_b")):
        assert isinstance(events[-1], TurnComplete)
        assert events[-1].response == f"None hello from {conversation} on m2"
