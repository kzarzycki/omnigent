"""A real server, host, runner and bridge for the end-to-end tests here.

They run against ``memory.py``'s fake sessions API and a fake GitHub, with idle windows of
a few seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import yaml
from starlette.datastructures import Headers

from omnigent.server import idle_queue
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_pull_request_store import PullRequestReport, SessionPullRequestStore
from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests._helpers.session import bundle_files, post_session_bundle

_HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("cloud_memory", _HERE / "memory.py")
memory = importlib.util.module_from_spec(_spec)
sys.modules["cloud_memory"] = memory
_spec.loader.exec_module(memory)


PR_URL = "https://github.com/example/repo/pull/1"


class Cloud(memory.FakeCloud):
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

    def session_of(self, text: str) -> str:
        """The cloud session that was sent *text*."""
        [cloud_id] = [cloud_id for cloud_id in list(self.events) if self.heard(cloud_id, text)]
        return cloud_id

    def finish(self, cloud_id: str) -> None:
        """End the turn a prompt with ``memory.WORK_MARK`` left running."""
        self.add(cloud_id, {"type": "result", "subtype": "success", "is_error": False})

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
class Stack:
    client: httpx.Client
    cloud: Cloud
    github: ThreadingHTTPServer
    host: Host
    workspace: Path
    database_uri: str

    def create(self, workspace: Path | None = None) -> str:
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
            metadata={"host_id": self.host.host_id, "workspace": str(workspace or self.workspace)},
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
            url=PR_URL,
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

    def runner_pids(self) -> list[int]:
        """Pids of every runner process on the host."""
        procs = memory.classify(memory.processes(self.host.proc.pid))
        return [proc["pid"] for proc in procs if proc["role"] == "runner"]

    def snapshot(self, session_id: str) -> dict:
        response = self.client.get(f"/v1/sessions/{session_id}")
        response.raise_for_status()
        return response.json()

    def wait_idle_exit(self, session_id: str) -> None:
        def gone() -> bool:
            snapshot = self.client.get(f"/v1/sessions/{session_id}").json()
            return not snapshot["runner_online"] and not self.runners(session_id)

        self.wait(f"the runner of {session_id} stayed", gone)


@contextlib.contextmanager
def running_stack(
    tmp_path: Path, *, agent_options: Mapping[str, object] | None = None
) -> Iterator[Stack]:
    """Start the stack under *tmp_path*; *agent_options* go into its ACP agent entry."""
    cloud = Cloud()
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
        **(agent_options or {}),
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
            yield Stack(client, cloud, github, host, workspace, database)
    finally:
        for server in (cloud, github):
            server.shutdown()
