"""An idle cloud session holds no runner, and whatever wakes it reaches the same cloud session.

A real server, host, runner and bridge, against ``memory.py``'s fake sessions API and a
fake GitHub. The bridge and runner idle windows are a few seconds.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import yaml
from starlette.datastructures import Headers

from omnigent.server import idle_queue, session_revival
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_pull_request_store import PullRequestReport, SessionPullRequestStore
from omnigent.tools.builtins.scheduled_tasks import reminder_prompt, reminder_rrule
from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests._helpers.session import bundle_files, post_session_bundle

# The gate caps a test at 90 s; these wait out real idle windows and a real reminder.
pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]

_HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("cloud_memory", _HERE / "memory.py")
memory = importlib.util.module_from_spec(_spec)
sys.modules["cloud_memory"] = memory
_spec.loader.exec_module(memory)


_PR_URL = "https://github.com/example/repo/pull/1"


class _Cloud(memory.FakeCloud):
    """The fake sessions API, also recording each archive call.

    A prompt holding ``MESSAGE <session id>`` has its cloud agent call
    ``sys_session_message`` for that session, over the bridge's MCP proxy.
    """

    def __init__(self) -> None:
        super().__init__()
        self.archived: list[str] = []
        self.servers: dict[str, list[str]] = {}

        class Handler(memory._Handler):
            def do_POST(handler) -> None:
                if handler.path.endswith("/archive"):
                    self.archived.append(handler.path.split("/")[-2])
                super().do_POST()

        self.RequestHandlerClass = Handler

    def add(self, session: str, payload: dict, source: str = "worker") -> int:
        request = payload.get("request") or {}
        if request.get("subtype") == "mcp_set_servers" and request.get("servers"):
            self.servers[session] = list(request["servers"])
        return super().add(session, payload, source)

    def turn(self, session: str, prompt: str, servers: list[str]) -> None:
        if match := re.search(r"MESSAGE (\w{32})", prompt):
            call = {
                "name": "sys_session_message",
                "arguments": {"session_id": match[1], "message": f"from {session}"},
            }
            self.add(
                session,
                {
                    "type": "control_request",
                    "request_id": str(uuid.uuid4()),
                    "request": {
                        "subtype": "mcp_message",
                        "server_name": self.servers[session][0],
                        "message": {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": call,
                        },
                    },
                },
            )
        super().turn(session, prompt, servers)

    def heard(self, cloud_id: str, text: str) -> int:
        """How many times a client sent *text* to the cloud session."""
        return sum(
            event["source"] == "client" and text in json.dumps(event["payload"])
            for event in list(self.events[cloud_id])
        )


class _GitHub(BaseHTTPRequestHandler):
    """One pull request, open until the server's ``merged`` flag is set."""

    def log_message(self, *_: object) -> None:
        pass

    def do_GET(self) -> None:
        merged = self.server.merged.is_set()  # type: ignore[attr-defined]
        body = json.dumps(
            {
                "state": "closed" if merged else "open",
                "merged": merged,
                "head": {"sha": "a" * 40},
                "labels": [],
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@dataclass
class _Stack:
    client: httpx.Client
    cloud: _Cloud
    github: ThreadingHTTPServer
    host: Host
    workspace: Path
    database_uri: str

    def create(self) -> str:
        spec = {
            "spec_version": 1,
            "name": "claude-cloud-idle",
            "executor": {"type": "omnigent", "config": {"harness": "acp:claude-cloud"}},
            "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
        }
        response = post_session_bundle(
            self.client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_id": self.host.host_id, "workspace": str(self.workspace)},
        )
        response.raise_for_status()
        return response.json().get("session_id") or response.json()["id"]

    def send(self, session_id: str, text: str, **event: str) -> None:
        content = [{"type": "input_text", "text": text}]
        self.client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": content}, **event},
        ).raise_for_status()

    def run_task(self, session_id: str, prompt: str) -> None:
        """Run a scheduled task that continues *session_id*, now."""
        task = self.client.post(
            "/v1/scheduled-tasks",
            json={
                "name": prompt,
                "prompt": prompt,
                "rrule": "FREQ=YEARLY",
                "timezone": "UTC",
                "agent_id": self.client.get(f"/v1/sessions/{session_id}").json()["agent_id"],
                "session_mode": "continue",
                "session_id": session_id,
            },
        )
        assert task.status_code < 300, task.text
        run = self.client.post(f"/v1/scheduled-tasks/{task.json()['id']}/run")
        assert run.status_code == 202, run.text

    def hold(self, session_id: str, text: str) -> None:
        """Save a ``queue_on_idle`` message as the server leaves one whose retries ran out."""
        event = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": text}]},
            delivery="queue_on_idle",
        )
        store = SqlAlchemyConversationStore(self.database_uri)
        asyncio.run(
            idle_queue.enqueue(store, session_id, event, user_id="local", headers=Headers({}))
        )

    def replies(self, session_id: str) -> int:
        response = self.client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200})
        response.raise_for_status()
        return sum(
            1
            for item in response.json()["data"]
            if item.get("role") == "assistant" and "ok" in json.dumps(item.get("content"))
        )

    def link_pr(self, session_id: str) -> None:
        """Link the PR as the server does on a host's report; a watch needs the link."""
        now = time.time()
        report = PullRequestReport(
            url=_PR_URL,
            provider="github",
            host="github.com",
            repository="example/repo",
            number=1,
            relationship="attached",
            first_seen_at=now,
            last_seen_at=now,
        )
        SessionPullRequestStore(self.database_uri).attach(session_id, report)

    def wait(self, what: str, ready: Callable[[], object], timeout_s: float = 60) -> None:
        try:
            poll_until(ready, timeout_s=timeout_s, interval_s=0.3)
        except AssertionError as exc:
            raise AssertionError(f"{what}\n{self.host.log_path.read_text()[-3000:]}") from exc

    def runners(self, session_id: str) -> list[int]:
        """Pids of the runner processes and terminals this session still holds."""
        procs = memory.classify(memory.processes(self.host.proc.pid))
        return [
            proc["pid"]
            for proc in procs
            if proc["session"] == session_id and proc["role"] in ("runner", "terminal-tmux")
        ]

    def wait_idle_exit(self, session_id: str) -> None:
        def gone() -> bool:
            snapshot = self.client.get(f"/v1/sessions/{session_id}").json()
            return not snapshot["runner_online"] and not self.runners(session_id)

        self.wait(f"the runner of {session_id} stayed", gone)


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[_Stack]:
    cloud = _Cloud()
    github = ThreadingHTTPServer(("127.0.0.1", 0), _GitHub)
    github.merged = threading.Event()  # type: ignore[attr-defined]
    # A PR URL can't name a port, so the server's GitHub API base is pointed at the fake.
    bootstrap = (
        "from omnigent.server import pr_watches\n"
        "pr_watches.GitHubFetcher._api = staticmethod("
        f"lambda _host: 'http://127.0.0.1:{github.server_address[1]}')\n"
        "from omnigent.cli import main\nmain()\n"
    )
    for server in (cloud, github):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {
        "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{cloud.server_address[1]}",
        "CLAUDE_CLOUD_TOKEN": "test",
        "CLAUDE_CLOUD_IDLE_EXIT_S": "3",
        "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
    }
    env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] = ",".join(env)
    agent = {
        "name": "Claude Cloud",
        "command": f"{sys.executable} {_HERE / 'claude_cloud_acp.py'}",
        "inject_system_prompt": False,
        "cancel_on_abandon": False,
        "env_passthrough": env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"].split(","),
    }
    config = {"acp": {"agents": [agent]}, "runner": {"released_idle_timeout_s": 3}}
    server_env = {
        "OMNIGENT_FEATURES": "one_time_automations",
        "OMNIGENT_PR_WATCH_POLL_S": "5",
    }
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with (
            isolated_local_server(tmp_path / "server", env=server_env, bootstrap=bootstrap) as url,
            isolated_host(tmp_path / "host", url, env=env, config=config) as host,
            httpx.Client(base_url=url, timeout=90) as client,
        ):
            host.wait_online(client, timeout=60)
            database = f"sqlite:///{tmp_path / 'server' / 'chat.db'}"
            yield _Stack(client, cloud, github, host, workspace, database)
    finally:
        for server in (cloud, github):
            server.shutdown()


def test_an_idle_cloud_session_holds_no_runner_and_wakes_into_the_same_one(
    stack: _Stack,
) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events
    assert stack.runners(session)
    stack.wait_idle_exit(session)

    # The server records why it left, so it is never counted as a crash.
    def recorded() -> bool:
        snapshot = stack.client.get(f"/v1/sessions/{session}").json()
        return snapshot["labels"].get(session_revival.IDLE_EXIT_LABEL_KEY) == snapshot["runner_id"]

    stack.wait("the idle exit was not recorded", recorded)

    # A typed message.
    stack.send(session, "second message")
    stack.wait("no reply after an idle exit", lambda: stack.replies(session) == 2)
    assert stack.cloud.heard(cloud_id, "second message")
    assert list(stack.cloud.events) == [cloud_id]

    # A session subscription.
    watched = stack.create()
    stack.send(watched, "hello")
    stack.wait("no reply from the watched session", lambda: stack.replies(watched) == 1)
    stack.client.post(
        f"/v1/sessions/{session}/subscriptions", json={"session_id": watched}
    ).raise_for_status()
    stack.wait_idle_exit(session)
    stack.send(watched, "finish a turn")
    stack.wait("subscription never woke", lambda: stack.cloud.heard(cloud_id, watched))
    stack.wait("no reply to the subscription", lambda: stack.replies(session) == 3)

    # A PR watch, on a PR the session links.
    stack.wait_idle_exit(session)
    stack.link_pr(session)
    stack.client.post(
        f"/v1/sessions/{session}/pr-watches",
        json={"pr_url": _PR_URL, "events": ["merged"]},
    ).raise_for_status()
    assert not stack.runners(session)
    stack.github.merged.set()  # type: ignore[attr-defined]
    stack.wait("PR watch never woke", lambda: stack.cloud.heard(cloud_id, _PR_URL))
    stack.wait("no reply to the PR watch", lambda: stack.replies(session) == 4)

    # A reminder, as sys_reminder_set saves it.
    stack.wait_idle_exit(session)
    snapshot = stack.client.get(f"/v1/sessions/{session}").json()
    when = (datetime.now(UTC) + timedelta(seconds=75)).replace(second=0, microsecond=0)
    stack.client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Reminder: look again",
            "prompt": reminder_prompt("look again", when),
            "rrule": reminder_rrule(when),
            "timezone": "UTC",
            "agent_id": snapshot["agent_id"],
            "session_mode": "continue",
            "session_id": session,
            "kind": "reminder",
            "first_run_at": int(when.timestamp()),
        },
    ).raise_for_status()
    time.sleep(1)
    assert not stack.runners(session)
    stack.wait("reminder never woke", lambda: stack.cloud.heard(cloud_id, "look again"), 150)
    stack.wait("no reply to the reminder", lambda: stack.replies(session) == 5)

    # Still one cloud session each, and archive ends this one once.
    assert len(stack.cloud.events) == 2
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == []
    response = stack.client.patch(f"/v1/sessions/{session}", json={"archived": True})
    assert response.status_code == 200, response.text
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == [cloud_id]

    # Delete starts a runner too, and it does not stay.
    stack.wait_idle_exit(watched)
    [watched_cloud] = [c for c in stack.cloud.events if c != cloud_id]
    response = stack.client.delete(f"/v1/sessions/{watched}")
    assert response.status_code == 200, response.text
    assert stack.cloud.archived == [cloud_id, watched_cloud]
    stack.wait("the delete-woken runner stayed", lambda: not stack.runners(watched))


def test_a_card_answer_a_session_message_and_a_scheduled_task_wake_an_exited_runner(
    stack: _Stack,
) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events

    # An answer to a question card.
    card = stack.client.post(
        f"/v1/sessions/{session}/questions",
        json={"questions": [{"question": "Ship it?", "options": [{"label": "Yes"}]}]},
    )
    card.raise_for_status()
    question_id = card.json()["question_id"]
    stack.wait_idle_exit(session)
    stack.client.post(
        f"/v1/sessions/{session}/elicitations/{question_id}/resolve",
        json={"action": "accept", "content": {"Ship it?": "Yes"}},
    ).raise_for_status()
    stack.wait("the answer never woke", lambda: stack.cloud.heard(cloud_id, question_id))
    stack.wait("no reply to the answer", lambda: stack.replies(session) == 2)

    # sys_session_message from another session's cloud agent.
    sender = stack.create()
    stack.send(sender, "hello")
    stack.wait("no reply from the sender", lambda: stack.replies(sender) == 1)
    [sender_cloud] = [c for c in stack.cloud.events if c != cloud_id]
    stack.wait_idle_exit(session)
    # A prompt sent while the sender's worker is still leaving can lose its tool call.
    stack.wait_idle_exit(sender)
    stack.send(sender, f"MESSAGE {session}")
    stack.wait(
        "the session message never woke",
        lambda: stack.cloud.heard(cloud_id, f"from {sender_cloud}"),
    )
    stack.wait("no reply to the session message", lambda: stack.replies(session) == 3)

    # A scheduled task that continues the session.
    stack.wait_idle_exit(session)
    stack.run_task(session, "scheduled look")
    stack.wait("the task never woke", lambda: stack.cloud.heard(cloud_id, "scheduled look"))
    stack.wait("no reply to the task", lambda: stack.replies(session) == 4)
    assert len(stack.cloud.events) == 2


def test_two_archives_while_the_runner_starts_end_the_cloud_session_once(stack: _Stack) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events
    stack.wait_idle_exit(session)

    def archive(_: int) -> httpx.Response:
        return stack.client.patch(f"/v1/sessions/{session}", json={"archived": True})

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(archive, range(2)))

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == [cloud_id]


def test_held_messages_are_sent_once_after_an_idle_exit(stack: _Stack) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events

    # One sent while the runner is gone is itself the wake, which reconnects the runner.
    stack.wait_idle_exit(session)
    stack.send(session, "queued after the exit", delivery="queue_on_idle")
    stack.wait("the queued message never woke", lambda: stack.replies(session) == 2)

    # One already saved goes out once another wake has relaunched the runner.
    stack.wait_idle_exit(session)
    stack.hold(session, "held across the exit")
    time.sleep(2)
    assert not stack.runners(session)
    assert stack.cloud.heard(cloud_id, "held across the exit") == 0
    stack.run_task(session, "wake it")
    stack.wait("the held message never went", lambda: stack.replies(session) == 4)

    stack.wait_idle_exit(session)
    for text in ("queued after the exit", "held across the exit", "wake it"):
        assert stack.cloud.heard(cloud_id, text) == 1, text
