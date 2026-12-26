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
        self.host_settings: dict[str, object] = {}
        self.workspace = root / "workspace"
        self.workspace.mkdir()

    @contextmanager
    def host(self, name: str, host_id: str | None = None) -> Iterator[Host]:
        config = {"acp": {"agents": [self.agent]}, "host": self.host_settings}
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


@pytest.mark.parametrize(
    "restartable", [False, True], ids=["own-to-shared", "shared-to-own"], indirect=True
)
def test_a_first_turn_moves_between_an_own_and_a_shared_runner(restartable: _Restartable) -> None:
    """The restarted host's settings differ, and the server asks the session to continue."""
    cloud = restartable.cloud
    restartable.host_settings["recover_interrupted_sessions"] = True
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        (session,) = stack.start(1, model="opus")
        cloud_id = stack.cloud_of[session]
        cloud.say(cloud_id, "one ")
        stack.wait("not streamed", lambda: "one " in stack.live_text(session))
        bridges = stack.processes("bridge")
        host_id = host.host_id
    # A bridge that outlives its host for a moment would take the turn's end for delivered.
    stack.wait("the bridge stayed", lambda: not any(map(_alive, bridges)))
    cloud.say(cloud_id, "two ")

    restartable.agent["shared_worker"] = not restartable.agent["shared_worker"]
    with restartable.host("second", host_id) as host:
        stack = restartable.stack(host)
        stack.cloud_of[session] = cloud_id
        stack.wait("not picked up", lambda: "two " in stack.live_text(session))
        cloud.end(cloud_id)
        stack.wait("not asked to continue", lambda: cloud.prompts(cloud_id) == 2)
        stack.finish(session, "three ")
        stack.send(session, "and then")
        stack.wait("the next message was not posted", lambda: cloud.prompts(cloud_id) == 3)
        stack.finish(session, "next")
        assert stack.errors(session) == [] and list(cloud.events) == [cloud_id]
        said = stack.stored_text(session).replace(f"{recovery._MARKER}{cloud_id}\n\n", "")
        assert said == "one two three next"


@pytest.mark.parametrize("restartable", [True], ids=["shared"], indirect=True)
def test_a_session_cut_off_twice_keeps_the_text_of_both_turns_once(
    restartable: _Restartable,
) -> None:
    """The runner dies under the first turn, then runner and host under the second."""
    cloud = restartable.cloud
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        (session,) = stack.start(1)
        cloud_id = stack.cloud_of[session]
        cloud.say(cloud_id, "one ")
        cloud.run_tool(cloud_id)  # what came before it is stored, though the turn fails
        cloud.say(cloud_id, "two ")
        stack.wait("not streamed", lambda: "two " in stack.live_text(session))
        bridges = stack.processes("bridge")
        stack.kill("runner")
        # A bridge that outlives its runner for a moment would take the turn's end for delivered.
        stack.wait("the bridge stayed", lambda: not bridges & stack.processes("bridge"))
        cloud.say(cloud_id, "three ")
        cloud.end(cloud_id)
        stack.send(session, "and then")
        stack.wait("no second message", lambda: cloud.prompts(cloud_id) == 2)
        stack.wait("not caught up", lambda: "three " in stack.live_text(session))
        bridges = stack.processes("bridge")
        for pid in {host.proc.pid, *stack.processes("runner")}:
            os.kill(pid, signal.SIGKILL)
        stack.wait("the bridge stayed", lambda: not any(map(_alive, bridges)))
        host_id = host.host_id
    assert "three " not in stack.stored_text(session)

    with restartable.host("second", host_id) as host:
        stack = restartable.stack(host)
        cloud.say(cloud_id, "next ")
        cloud.end(cloud_id)

        def stored() -> bool:
            # The server asks for the session to continue, unless that was the second message.
            if cloud.prompts(cloud_id) == 3 and cloud.events[cloud_id][-1]["source"] == "worker":
                if cloud.events[cloud_id][-1]["payload"]["type"] != "result":
                    cloud.end(cloud_id)
            return "next " in stack.stored_text(session)

        # It does so by itself, once it has given the first host up.
        stack.wait("the turn never ended", stored, timeout_s=150)
        said = stack.stored_text(session).replace(f"{recovery._MARKER}{cloud_id}\n\n", "")
        assert said == "one two three next "


def _alive(pid: int) -> bool:
    return Path(f"/proc/{pid}").exists()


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


@pytest.mark.parametrize(
    ("restartable", "ending", "when", "post_s"),
    [
        (False, "stop_session", "starting", 1.5),
        (False, "stop_session", "posted", 1.5),
        (False, "stop_session", "posted", 8),
        (False, "archive", "posted", 1.5),
        (False, "archive", "posted", 8),
        (False, "delete", "starting", 1.5),
        (False, "delete", "posted", 8),
        (True, "stop_session", "posted", 8),
        (True, "archive", "posted", 8),
    ],
    indirect=["restartable"],
)
def test_ending_a_session_being_created_leaves_no_turn_running(
    restartable: _Restartable, ending: str, when: str, post_s: float
) -> None:
    """Ended while the bridge starts, or while a POST that outlasts the bridge is out."""
    cloud = restartable.cloud
    posted = threading.Event()
    archived: list[str] = []
    answers = cloud.RequestHandlerClass

    class SlowToCreate(answers):
        def do_POST(self) -> None:
            if self.path.rstrip("/").endswith("/sessions"):
                posted.set()
                time.sleep(post_s)
            elif self.path.endswith("/archive"):
                archived.append(self.path.split("/")[-2])
            super().do_POST()

    cloud.RequestHandlerClass = SlowToCreate
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        session = stack.create()
        stack.send(session, "work on it")
        if when == "starting":
            stack.wait("no bridge", lambda: stack.processes("bridge"))
        else:
            assert posted.wait(60), "no cloud session was asked for"
        url = f"/v1/sessions/{session}"
        if ending == "stop_session":
            event = {"type": "stop_session", "data": {}}
            stack.client.post(f"{url}/events", json=event).raise_for_status()
        elif ending == "archive":
            stack.client.patch(url, json={"archived": True}).raise_for_status()
        else:
            stack.client.delete(url).raise_for_status()
        time.sleep(post_s + _INTERRUPT_WINDOW_S)
        # A bridge stopped before it asked for a cloud session leaves none behind.
        made = list(cloud.events)
        assert len(made) == 1 or when == "starting"
        assert cloud.interrupted == made
        if ending != "stop_session":
            assert archived == made


def _bridge_module():
    spec = importlib.util.spec_from_file_location("bridge", _HERE / "claude_cloud_acp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_turn_cancelled_before_its_create_asks_for_no_cloud_session(tmp_path: Path) -> None:
    """A cancel can be read before the turn's thread gets to the create call."""
    bridge = _bridge_module()
    asked: list[object] = []
    bridge.create_cloud_session = lambda *args, **_: asked.append(args)
    session = bridge.Session(str(tmp_path), "acp")
    session.cancelled.set()
    assert bridge._create("acp", session, "go") is True
    assert asked == [] and session.cloud_id is None


def test_the_detached_create_hands_back_what_the_api_said(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cloud = recovery._Cloud()
    status = [429]
    answers = cloud.RequestHandlerClass

    class Refusing(answers):
        def do_POST(self) -> None:
            self.send_response(status[0])
            self.send_header("Retry-After", "7")
            self.send_header("Content-Length", "0")
            self.end_headers()

    cloud.RequestHandlerClass = Refusing
    threading.Thread(target=cloud.serve_forever, daemon=True).start()
    monkeypatch.setenv("CLAUDE_CLOUD_API_BASE", f"http://127.0.0.1:{cloud.server_address[1]}")
    monkeypatch.setenv("CLAUDE_CLOUD_TOKEN", "test")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    bridge = _bridge_module()
    source = {"remote_url": "https://github.com/example/repo"}
    request = {"text": "go", "cwd": str(tmp_path), "source": source, "servers": []}
    try:
        with pytest.raises(bridge.RemoteCapacityRefused) as refused:
            bridge.create_outside("token", **request)
        assert refused.value.retry_after == 7
        status[0] = 500
        with pytest.raises(RuntimeError, match=r"could not create the cloud session.*500"):
            bridge.create_outside("token", **request)
    finally:
        cloud.shutdown()


@pytest.mark.parametrize("restartable", [False, True], ids=["own", "shared"], indirect=True)
def test_a_turn_that_ends_while_the_host_stops_is_kept_once_after_restart(
    restartable: _Restartable, tmp_path: Path
) -> None:
    """A turn ending after the host stops and before the bridge exits is stored once on restart."""
    leaving_marker = tmp_path / "leaving"
    release_marker = tmp_path / "release"
    shim = tmp_path / "hold_leave.py"
    shim.write_text(
        "import importlib.util, pathlib, sys, time\n"
        "spec = importlib.util.spec_from_file_location('bridge', sys.argv[1])\n"
        "bridge = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(bridge)\n"
        "leaving = pathlib.Path(sys.argv[2])\n"
        "release = pathlib.Path(sys.argv[3])\n"
        "original = bridge.end_children\n"
        "def hold(*args, **kwargs):\n"
        "    if not release.exists():\n"
        "        leaving.write_text('1')\n"
        "        deadline = time.monotonic() + 30\n"
        "        while not release.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.05)\n"
        "    return original(*args, **kwargs)\n"
        "bridge.end_children = hold\n"
        "bridge.serve()\n"
    )
    restartable.env["CLAUDE_CLOUD_LEAVE_BOUND_S"] = "30"
    restartable.env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] += ",CLAUDE_CLOUD_LEAVE_BOUND_S"
    restartable.agent["env_passthrough"] = [
        *restartable.agent["env_passthrough"],
        "CLAUDE_CLOUD_LEAVE_BOUND_S",
    ]
    bridge_path = _HERE / "claude_cloud_acp.py"
    restartable.agent["command"] = (
        f"{sys.executable} {shim} {bridge_path} {leaving_marker} {release_marker}"
    )

    cloud = restartable.cloud
    with restartable.host("first") as host:
        stack = restartable.stack(host)
        (session,) = stack.start(1)
        cloud_id = stack.cloud_of[session]
        cloud.say(cloud_id, "one ")
        stack.wait("not streamed", lambda: "one " in stack.live_text(session))
        bridges = stack.processes("bridge")
        assert bridges
        host_id = host.host_id
        os.kill(host.proc.pid, signal.SIGTERM)
        stack.wait("bridge never entered leave()", leaving_marker.exists, timeout_s=30)
        assert any(map(_alive, bridges))
        # The cloud turn finishes after the host stopped and while the old bridge is still alive.
        cloud.say(cloud_id, "two ")
        cloud.end(cloud_id)
        time.sleep(1.5)
        assert any(map(_alive, bridges))
        release_marker.write_text("1")
        stack.wait("the bridge stayed", lambda: not any(map(_alive, bridges)), timeout_s=30)
    stack.wait("the runner stayed", lambda: not stack.snapshot(session)["runner_online"])

    with restartable.host("second", host_id) as host:
        stack = restartable.stack(host)
        stack.send(session, "and then")
        stack.wait("the next message was not posted", lambda: cloud.prompts(cloud_id) == 2)
        cloud.say(cloud_id, "next")
        cloud.end(cloud_id)
        stack.wait("the turn never ended", lambda: "next" in stack.stored_text(session))
        text = stack.stored_text(session)
        assert text.count("one ") == text.count("two ") == text.count("next") == 1
        assert text.index("one ") < text.index("two ") < text.index("next")


def test_a_turn_that_ends_while_the_bridge_leaves_is_not_marked_seen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A turn ending during leave(), detach(), or parent death must stay unseen."""
    bridge = _bridge_module()
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "sessions.json")
    monkeypatch.setattr(bridge, "LEAVE_BOUND_S", 0)
    sent: list[dict] = []
    monkeypatch.setattr(bridge, "send", sent.append)
    monkeypatch.setattr(bridge, "_posting", set())

    in_turn = threading.Event()
    finish_turn = threading.Event()
    in_end_children = threading.Event()
    release_children = threading.Event()

    def slow_turn(acp_id: str, *_: object) -> str:
        in_turn.set()
        assert finish_turn.wait(10)
        session = bridge.SESSIONS[acp_id]
        session.mirrored = 5
        session.usage.note({"type": "result", "usage": {"input_tokens": 10, "output_tokens": 5}})
        return "end_turn"

    def slow_end_children(*_: object) -> None:
        in_end_children.set()
        assert release_children.wait(10)

    monkeypatch.setattr(bridge, "run_turn", slow_turn)
    monkeypatch.setattr(bridge, "end_children", slow_end_children)

    session = bridge.SESSIONS["acp"] = bridge.Session(str(tmp_path), "acp")
    session.cloud_id = "cse_leaving_turn"
    session.running = True
    params = {"sessionId": "acp", "prompt": [{"type": "text", "text": "go"}], "_meta": {}}
    turn = threading.Thread(target=bridge.handle_prompt, args=({"id": 1, "params": params},))
    turn.start()
    assert in_turn.wait(10)

    leaving = threading.Thread(target=bridge.leave)
    leaving.start()
    assert in_end_children.wait(10)

    finish_turn.set()
    turn.join(10)
    assert not turn.is_alive()
    release_children.set()
    leaving.join(10)
    assert not leaving.is_alive()
    assert bridge._leaving and session.detached.is_set()
    assert sent == []
    assert "seen:cse_leaving_turn" not in bridge.recall()
    assert "usage:cse_leaving_turn" not in bridge.recall()

    # Each _detaching() condition works on its own.
    def mirrored_turn(acp_id: str, *_: object) -> str:
        bridge.SESSIONS[acp_id].mirrored = 5
        return "end_turn"

    monkeypatch.setattr(bridge, "run_turn", mirrored_turn)
    bridge._leaving = True
    session.detached.clear()
    session.mirrored = 0
    bridge.handle_prompt({"id": 2, "params": params})
    assert sent == []
    assert "seen:cse_leaving_turn" not in bridge.recall()

    bridge._leaving = False
    session.detached.set()
    session.mirrored = 0
    bridge.handle_prompt({"id": 3, "params": params})
    assert sent == []
    assert "seen:cse_leaving_turn" not in bridge.recall()

    # Also when the parent runner is already gone before watch_lifetime wakes up.
    bridge._leaving = False
    session.detached.clear()
    session.mirrored = 0
    monkeypatch.setattr(bridge, "_parent_pid", os.getppid() + 1)
    bridge.handle_prompt({"id": 4, "params": params})
    assert sent == []
    assert "seen:cse_leaving_turn" not in bridge.recall()

    # Detaching between usage recording and send() stops send() and seen:.
    monkeypatch.setattr(bridge, "_parent_pid", 0)
    orig_remember = bridge.remember

    def detach_on_usage(key: str, value: str) -> None:
        orig_remember(key, value)
        if key == "usage:cse_leaving_turn":
            session.detached.set()

    monkeypatch.setattr(bridge, "remember", detach_on_usage)

    def turn_with_usage(acp_id: str, *_: object) -> str:
        s = bridge.SESSIONS[acp_id]
        s.mirrored = 5
        s.usage.note({"type": "result", "usage": {"input_tokens": 10, "output_tokens": 5}})
        return "end_turn"

    monkeypatch.setattr(bridge, "run_turn", turn_with_usage)
    bridge.handle_prompt({"id": 5, "params": params})
    assert sent == []
    assert "seen:cse_leaving_turn" not in bridge.recall()

    # Detaching during send() stops seen: from being recorded.
    session.detached.clear()
    session.mirrored = 0
    monkeypatch.setattr(bridge, "remember", orig_remember)

    def detach_in_send(msg: dict) -> None:
        sent.append(msg)
        session.detached.set()

    monkeypatch.setattr(bridge, "send", detach_in_send)
    bridge.handle_prompt({"id": 6, "params": params})
    assert len(sent) == 1
    assert "seen:cse_leaving_turn" not in bridge.recall()
