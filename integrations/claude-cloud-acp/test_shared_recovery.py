"""A shared harness worker, or the bridge in it, dies under running turns: each is picked up once.

The real server, host, runners, worker and bridge of ``local_stack``, against its fake
sessions API. The test plays the cloud agents, so it decides what they say while nothing listens.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sys
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import local_stack
import pytest
from local_stack import memory

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]

_HERE = Path(__file__).parent
_MARKER = "cloud session: https://claude.ai/code/"
_USAGE = {"input_tokens": 100, "output_tokens": 10}


class _Cloud(local_stack.Cloud):
    """Cloud agents that say and do only what the test tells them to."""

    def __init__(self) -> None:
        super().__init__()
        self.interrupted: list[str] = []
        self.said: dict[str, int] = {}

    def turn(self, session: str, _prompt: str, servers: list[str]) -> None:
        if servers:
            self.servers[session] = servers
        self.add(session, {"type": "system", "subtype": "init", "model": "test-model"})

    def add(self, session: str, payload: dict, source: str = "worker") -> int:
        number = super().add(session, payload, source)
        if (payload.get("request") or {}).get("subtype") == "interrupt":
            self.interrupted.append(session)
            self.end(session)
        return number

    def say(self, session: str, text: str) -> None:
        self.said[session] = self.said.get(session, 0) + 1
        message = {"id": uuid.uuid4().hex, "usage": _USAGE}
        message["content"] = [{"type": "text", "text": text}]
        self.add(session, {"type": "assistant", "message": message})

    def run_tool(self, session: str) -> None:
        """Have the cloud agent run a tool of its own VM."""
        call = {"type": "tool_use", "id": uuid.uuid4().hex, "name": "Bash", "input": {}}
        done = {"type": "tool_result", "tool_use_id": call["id"], "content": "done"}
        self.add(session, {"type": "assistant", "message": {"content": [call]}})
        self.add(session, {"type": "user", "message": {"content": [done]}})

    def end(self, session: str) -> None:
        """End the turn, reporting what the cloud session spent since it started."""
        spent = {key: tokens * self.said.get(session, 0) for key, tokens in _USAGE.items()}
        result = {"type": "result", "subtype": "success", "is_error": False, "usage": spent}
        self.add(session, result)

    def ask(self, session: str, **request: object) -> str:
        """Have the cloud agent wait on this host for something."""
        request_id = str(uuid.uuid4())
        self.add(
            session, {"type": "control_request", "request_id": request_id, "request": request}
        )
        return request_id

    def call_tool(self, session: str, name: str, arguments: dict) -> str:
        call = {"jsonrpc": "2.0", "id": 9, "method": "tools/call"}
        call["params"] = {"name": name, "arguments": arguments}
        server = self.servers[session][0]
        return self.ask(session, subtype="mcp_message", server_name=server, message=call)

    def answers(self, session: str, request_id: str) -> list[dict]:
        """What this host answered to the request, each time it did."""
        found = [
            event["payload"]["response"]
            for event in list(self.events[session])
            if event["payload"].get("type") == "control_response"
        ]
        return [answer for answer in found if answer.get("request_id") == request_id]

    def prompts(self, session: str) -> int:
        """How many messages the cloud session got."""
        return sum(
            event["source"] == "client" and event["payload"].get("type") == "user"
            for event in list(self.events[session])
        )


@dataclass
class _Stack(local_stack.Stack):
    cloud_of: dict[str, str] = field(default_factory=dict)

    def start(self, count: int, model: str | None = None) -> list[str]:
        """*count* sessions, each in its first turn with its cloud session created."""
        sessions = [self.create() for _ in range(count)]
        for session in sessions if model else []:
            self.client.patch(
                f"/v1/sessions/{session}", json={"model_override": model}
            ).raise_for_status()
        self.send_all(sessions, "work on it")
        self.wait("no cloud sessions", lambda: len(self.cloud.events) == count)
        for session in sessions:
            self.wait("the turn never showed", lambda s=session: _MARKER in self.live_text(s))
            self.cloud_of[session] = self.live_text(session).split(_MARKER)[1].split()[0]
        assert len(set(self.cloud_of.values())) == count
        return sessions

    def send_all(self, sessions: list[str], text: str) -> None:
        with ThreadPoolExecutor(len(sessions)) as pool:
            list(pool.map(lambda session: self.send(session, text), sessions))

    def finish(self, session: str, text: str) -> None:
        self.cloud.say(self.cloud_of[session], text)
        self.cloud.end(self.cloud_of[session])
        self.wait("the turn never ended", lambda: self.status(session) == "idle")

    def snapshot(self, session: str) -> dict:
        response = self.client.get(f"/v1/sessions/{session}")
        response.raise_for_status()
        return response.json()

    def status(self, session: str) -> str:
        return self.snapshot(session)["status"]

    def cards(self, session: str) -> list[str]:
        return [card["elicitation_id"] for card in self.snapshot(session)["pending_elicitations"]]

    def interrupt(self, session: str) -> None:
        self.client.post(
            f"/v1/sessions/{session}/events", json={"type": "interrupt", "data": {}}
        ).raise_for_status()

    def errors(self, session: str) -> list[dict]:
        return [item for item in self.items(session) if item["type"] == "error"]

    def items(self, session: str) -> list[dict]:
        response = self.client.get(f"/v1/sessions/{session}/items", params={"limit": 200})
        response.raise_for_status()
        return sorted(response.json()["data"], key=lambda item: item.get("position", 0))

    def stored_text(self, session: str) -> str:
        return "".join(
            part.get("text", "")
            for item in self.items(session)
            if item.get("role") == "assistant"
            for part in item.get("content") or []
        )

    def live_text(self, session: str) -> str:
        """Stored text and what a client that opens the session now is shown of the turn."""
        text = [self.stored_text(session)]
        with self.client.stream("GET", f"/v1/sessions/{session}/stream") as response:
            for line in response.iter_lines():
                if not line.startswith("data: {"):
                    continue
                event = json.loads(line[6:])
                if event.get("type") == "response.output_text.delta":
                    text.append(event["delta"])
                if event.get("type") == "session.changed_files.invalidated":
                    break
        return "".join(text)

    def processes(self, role: str) -> set[int]:
        procs = memory.classify(memory.processes(self.host.proc.pid))
        return {proc["pid"] for proc in procs if proc["role"] == role}

    def kill(self, role: str) -> set[int]:
        """SIGKILL every process of *role*; one runner may have one, or each session its own."""
        killed = self.processes(role)
        assert killed, role
        for pid in killed:
            os.kill(pid, signal.SIGKILL)
        return killed

    def kill_and_replace(self, role: str) -> None:
        killed = self.kill(role)

        def replaced() -> bool:
            now = self.processes("bridge")
            return len(self.processes(role) - killed) >= len(killed) and bool(now)

        self.wait(f"no new {role}", replaced)


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[_Stack]:
    cloud = _Cloud()
    threading.Thread(target=cloud.serve_forever, daemon=True).start()
    env = {
        "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{cloud.server_address[1]}",
        "CLAUDE_CLOUD_TOKEN": "test",
        "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
    }
    env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] = ",".join(env)
    agent = {
        "name": "Claude Cloud",
        "command": f"{sys.executable} {_HERE / 'claude_cloud_acp.py'}",
        "inject_system_prompt": False,
        "cancel_on_abandon": False,
        "shared_worker": True,
        "env_passthrough": env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","),
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with (
            isolated_local_server(tmp_path / "server") as url,
            isolated_host(
                tmp_path / "host", url, env=env, config={"acp": {"agents": [agent]}}
            ) as host,
            httpx.Client(base_url=url, timeout=90) as client,
        ):
            host.wait_online(client, timeout=60)
            database = f"sqlite:///{tmp_path / 'server' / 'chat.db'}"
            yield _Stack(client, cloud, None, host, workspace, database)
    finally:
        cloud.shutdown()


@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_ten_turns_outlive_a_killed_process_with_their_output_shown_once(
    stack: _Stack, victim: str
) -> None:
    sessions = stack.start(10)
    for session in sessions:
        stack.cloud.say(stack.cloud_of[session], "one ")
    for session in sessions:
        stack.wait("not streamed", lambda s=session: "one " in stack.live_text(s))

    assert len(stack.processes("runner")) == 1
    assert len(stack.kill(victim)) == 1  # so this one takes all ten turns down
    done, *working = sessions
    for session in sessions:
        stack.cloud.say(stack.cloud_of[session], "two ")
    stack.cloud.end(stack.cloud_of[done])  # this one is over before anything listens again
    stack.wait("the finished turn never ended", lambda: stack.status(done) == "idle")
    for session in working:
        stack.wait("not picked up", lambda s=session: "two " in stack.live_text(s))
        assert stack.status(session) == "running"
    for session in working:
        stack.finish(session, "three")

    for session in sessions:
        said = "one two " if session == done else "one two three"
        assert stack.stored_text(session) == f"{_MARKER}{stack.cloud_of[session]}\n\n{said}"
        assert not stack.errors(session)
        assert stack.cloud.prompts(stack.cloud_of[session]) == 1
    assert len(stack.cloud.events) == 10

    # A later turn of the same sessions, on the process that took over.
    pair = sessions[:2]
    stack.send_all(pair, "and more")
    for session in pair:
        cloud_id = stack.cloud_of[session]
        stack.wait("never posted", lambda c=cloud_id: stack.cloud.prompts(c) == 2)
        stack.cloud.say(cloud_id, "four ")
        stack.wait("not streamed", lambda s=session: "four " in stack.live_text(s))
    stack.kill(victim)
    for session in pair:
        stack.finish(session, "five")
        assert stack.stored_text(session).endswith("four five")
        assert stack.stored_text(session).count("four") == 1
        assert stack.stored_text(session).count(_MARKER) == 1
        assert stack.cloud.prompts(stack.cloud_of[session]) == 2
    assert len(stack.cloud.events) == 10


@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_a_process_killed_again_fails_the_turn_once_and_the_next_message_works(
    stack: _Stack, victim: str
) -> None:
    (session,) = stack.start(1)
    cloud_id = stack.cloud_of[session]
    stack.kill_and_replace(victim)
    stack.cloud.say(cloud_id, "one ")
    stack.wait("not picked up", lambda: "one " in stack.live_text(session))

    stack.kill(victim)

    stack.wait("the turn never failed", lambda: stack.status(session) == "failed")
    errors = stack.errors(session)
    assert len(errors) == 1 and errors[0]["message"]
    stack.cloud.end(cloud_id)
    stack.send(session, "and now")
    stack.wait("never posted", lambda: stack.cloud.prompts(cloud_id) == 2)
    stack.finish(session, "back")
    assert stack.stored_text(session).endswith("back")
    assert list(stack.cloud.events) == [cloud_id]


@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_a_tool_call_cut_off_by_the_death_runs_once_and_its_turn_goes_on(
    stack: _Stack, victim: str
) -> None:
    (session,) = stack.start(1)
    cloud_id = stack.cloud_of[session]
    reader = stack.create()  # the message starts its runner, so the call is still running below
    arguments = {"session_id": reader, "message": "read this"}
    request = stack.cloud.call_tool(cloud_id, "sys_session_message", arguments)

    stack.kill(victim)

    stack.wait("the call got no answer", lambda: stack.cloud.answers(cloud_id, request))
    stack.finish(session, "went on")
    assert stack.stored_text(session).endswith("went on")
    assert len(stack.cloud.answers(cloud_id, request)) == 1
    others = [other for other in stack.cloud.events if other != cloud_id]
    assert sum(stack.cloud.heard(other, "read this") for other in others) <= 1
    assert not stack.errors(session)


@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_an_approval_card_open_at_the_death_is_asked_again_and_only_the_new_one_stays(
    stack: _Stack, victim: str
) -> None:
    (session,) = stack.start(1)
    cloud_id = stack.cloud_of[session]
    bash = {"tool_name": "Bash", "tool_use_id": "call-1", "input": {"command": "ls"}}
    request = stack.cloud.ask(cloud_id, subtype="can_use_tool", **bash)
    stack.wait("no card", lambda: stack.cards(session))
    (old,) = stack.cards(session)

    stack.kill(victim)

    stack.wait("not asked again", lambda: stack.cards(session) not in ([], [old]))
    (card,) = stack.cards(session)
    stack.client.post(
        f"/v1/sessions/{session}/elicitations/{card}/resolve",
        json={"action": "accept", "content": {"answer": "Allow"}},
    ).raise_for_status()
    stack.wait("the answer never arrived", lambda: stack.cloud.answers(cloud_id, request))
    (answer,) = stack.cloud.answers(cloud_id, request)
    assert answer["response"]["behavior"] == "allow"
    stack.finish(session, "ran it")
    assert stack.cards(session) == []
    assert stack.stored_text(session).endswith("ran it")


@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_a_message_sent_during_the_turn_is_delivered_once_after_it(
    stack: _Stack, victim: str
) -> None:
    (session,) = stack.start(1)
    cloud_id = stack.cloud_of[session]
    stack.cloud.say(cloud_id, "one ")
    stack.wait("not streamed", lambda: "one " in stack.live_text(session))
    stack.send(session, "and then this")

    stack.kill(victim)

    stack.cloud.say(cloud_id, "two")
    stack.cloud.end(cloud_id)
    stack.wait("never delivered", lambda: stack.cloud.heard(cloud_id, "and then this"))
    stack.finish(session, "three")
    assert stack.stored_text(session).endswith("one twothree")
    assert stack.cloud.prompts(cloud_id) == 2
    assert stack.cloud.heard(cloud_id, "and then this") == 1
    # Three answers' tokens, however often each was mirrored.
    (used,) = stack.snapshot(session)["usage_by_model"].values()
    assert (used["input_tokens"], used["output_tokens"]) == (300, 30)


@pytest.mark.parametrize("cancel", ["before", "during", "after"])
@pytest.mark.parametrize("victim", ["harness-worker", "bridge"])
def test_a_turn_cancelled_around_the_death_ends_cancelled_here_and_in_the_cloud(
    stack: _Stack, victim: str, cancel: str
) -> None:
    (session,) = stack.start(1)
    cloud_id = stack.cloud_of[session]
    if cancel == "before":
        doomed = stack.processes(victim)
        with ThreadPoolExecutor(1) as pool:  # it returns only once the turn is over
            interrupting = pool.submit(stack.interrupt, session)
            poll_until(lambda: stack.cloud.interrupted, interval_s=0.01)
            for pid in doomed:
                with contextlib.suppress(ProcessLookupError):  # the turn may have ended first
                    os.kill(pid, signal.SIGKILL)
            interrupting.result()
    elif cancel == "during":
        stack.kill(victim)
        stack.interrupt(session)
    else:
        stack.kill_and_replace(victim)
        stack.cloud.say(cloud_id, "one ")
        stack.wait("not picked up", lambda: "one " in stack.live_text(session))
        stack.interrupt(session)

    stack.wait("the turn never ended", lambda: stack.status(session) == "idle")
    stack.wait("the cloud was not told", lambda: cloud_id in stack.cloud.interrupted)
    assert not stack.errors(session)
    assert stack.cloud.prompts(cloud_id) == 1

    stack.send(session, "something else")
    stack.wait("never posted", lambda: stack.cloud.prompts(cloud_id) == 2)
    stack.finish(session, "done")
    assert stack.stored_text(session).endswith("done")
    assert list(stack.cloud.events) == [cloud_id]
