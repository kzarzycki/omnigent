"""A stopped runner or host leaves the cloud turns under it running; only Stop ends one."""

from __future__ import annotations

import importlib.util
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]

_HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("recovery", _HERE / "test_shared_recovery.py")
recovery = importlib.util.module_from_spec(_spec)
sys.modules["recovery"] = recovery
_spec.loader.exec_module(recovery)

# An interrupt went out within a second of the stop; this is what "none came" waits.
_INTERRUPT_WINDOW_S = 6


class _Restartable:
    """The stack of the recovery tests, on a host that can be started again."""

    def __init__(self, root: Path, url: str, client: httpx.Client, *, shared: bool) -> None:
        self.root, self.url, self.client = root, url, client
        self.cloud = recovery._Cloud()
        threading.Thread(target=self.cloud.serve_forever, daemon=True).start()
        self.env = {
            "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{self.cloud.server_address[1]}",
            "CLAUDE_CLOUD_TOKEN": "test",
            "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
            "XDG_STATE_HOME": str(root / "state"),
        }
        names = list(self.env)
        self.env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] = ",".join(names)
        # As an entry written by hand: nothing says what an abandoned turn does.
        self.agent = {
            "name": "Claude Cloud",
            "command": f"{sys.executable} {_HERE / 'claude_cloud_acp.py'}",
            "inject_system_prompt": False,
            "shared_worker": shared,
            "env_passthrough": names,
        }
        self.workspace = root / "workspace"
        self.workspace.mkdir()

    @contextmanager
    def host(self, name: str, host_id: str | None = None) -> Iterator[Host]:
        config = {"acp": {"agents": [self.agent]}}
        with isolated_host(
            self.root / name, self.url, env=self.env, config=config, host_id=host_id, name="cloud"
        ) as host:
            host.wait_online(self.client, timeout=60)
            yield host

    def stack(self, host: Host) -> recovery._Stack:
        return recovery._Stack(self.client, self.cloud, None, host, self.workspace, "")


@pytest.fixture
def restartable(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[_Restartable]:
    with (
        isolated_local_server(tmp_path / "server") as url,
        httpx.Client(base_url=url, timeout=90) as client,
    ):
        found = _Restartable(tmp_path, url, client, shared=getattr(request, "param", False))
        yield found
        found.cloud.shutdown()


@pytest.mark.parametrize(
    ("restartable", "stopped", "signum"),
    [
        (False, "runner", signal.SIGTERM),
        (True, "runner", signal.SIGKILL),
        (True, "host", signal.SIGTERM),
        (False, "host", signal.SIGKILL),
    ],
    ids=["own-runner-term", "shared-runner-kill", "shared-host-term", "own-host-kill"],
    indirect=["restartable"],
)
def test_a_turn_outlives_a_stopped_runner_or_host(
    restartable: _Restartable, stopped: str, signum: signal.Signals
) -> None:
    cloud = restartable.cloud
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        (session,) = stack.start(1)
        cloud_id = stack.cloud_of[session]
        cloud.say(cloud_id, "one ")
        stack.wait("not streamed", lambda: "one " in stack.live_text(session))
        for pid in {host.proc.pid} if stopped == "host" else stack.processes("runner"):
            os.kill(pid, signum)
        cloud.say(cloud_id, "two ")
        time.sleep(_INTERRUPT_WINDOW_S)
        assert cloud.interrupted == []
        host_id = host.host_id
    # A killed runner is replaced at once, and the new one outlives its host for a moment: a
    # message sent now would go to it and be cut off again.
    stack.wait("the runner stayed", lambda: not stack.snapshot(session)["runner_online"])

    with restartable.host("second", host_id) as host:
        stack = restartable.stack(host)
        cloud.say(cloud_id, "three")
        cloud.end(cloud_id)
        stack.send(session, "and then")
        stack.wait("the next message was not posted", lambda: cloud.prompts(cloud_id) == 2)
        assert cloud.interrupted == [] and list(cloud.events) == [cloud_id]
        cloud.say(cloud_id, "next")
        cloud.end(cloud_id)
        stack.wait("the turn never ended", lambda: "next" in stack.stored_text(session))
        text = stack.stored_text(session)
        assert text.count("two ") == text.count("three") == text.count("next") == 1
        assert text.index("two ") < text.index("three") < text.index("next")


def test_stop_still_ends_the_cloud_turn(restartable: _Restartable) -> None:
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        (session,) = stack.start(1)
        restartable.cloud.say(stack.cloud_of[session], "one ")
        stack.wait("not streamed", lambda: "one " in stack.live_text(session))
        stack.interrupt(session)
        stack.wait("no interrupt", lambda: restartable.cloud.interrupted)
        assert restartable.cloud.interrupted == [stack.cloud_of[session]]


def test_stop_before_the_cloud_session_exists_ends_its_turn(restartable: _Restartable) -> None:
    """The bridge has not told Omnigent its session yet, so the Stop has nothing to name."""
    restartable.agent["command"] = f"bash -c 'sleep 0.6; exec {restartable.agent['command']}'"
    cloud = restartable.cloud
    answers = cloud.RequestHandlerClass

    class SlowToCreate(answers):
        def do_POST(self) -> None:
            if self.path.rstrip("/").endswith("/sessions"):
                time.sleep(1)  # with the start, longer than the runner waits for a stopped turn
            super().do_POST()

    cloud.RequestHandlerClass = SlowToCreate
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        session = stack.create()
        stack.send(session, "work on it")
        stack.wait("no bridge", lambda: stack.processes("bridge"))
        assert not cloud.events
        stack.interrupt(session)
        # A bridge that starts too late to be sent the prompt leaves no cloud turn at all.
        time.sleep(_INTERRUPT_WINDOW_S)
        assert cloud.interrupted == list(cloud.events)
        print("cloud sessions made:", len(cloud.events))
